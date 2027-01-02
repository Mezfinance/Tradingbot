"""Live dashboard (11-04): the paper books' trades streamed to a browser as they happen, plus the report tables.

Served by the health server (`health.start_health_server`) on `health_port`, behind a password: the Fly secret
`DASHBOARD_TOKEN` (no secret = no dashboard; /health stays open for Fly's check). Open
`https://<app>.fly.dev/?key=<token>` once: it sets a cookie, so the plain address works afterwards.

  /             the page (no build step, one HTML file)
  /api/stream   server-sent events: `init` (every position of the running books + the launch scorer's pools of
                the last day), then `delta` (changed rows) and `fill` (new trades) every POLL_S, `summary`
                (backtest notes, downtime) every SUMMARY_S, comments as keep-alives
  /api/summary  the latest summary as JSON

11-05: the page computes every table itself (equity, return, drawdown, win rate, ideal outcomes, real vs ideal)
from the raw rows, so the tables move with each trade. One shared `Live` poller reads the rows on read-only
connections of its own (no journal lock; sqlite releases the GIL while reading) and versions each changed row,
so a page costs no database reads. The summary extras come from a low-priority child process
(`python -m tradingbot dashboard-summary PATH`)."""
from __future__ import annotations

import hmac
import json
import logging
import os
import subprocess
import sys
import threading
import time

from tradingbot.config import Config
from tradingbot.journal import Journal

log = logging.getLogger(__name__)

POLL_S = 2.0  # new fills are looked for this often
SUMMARY_S = 300  # the tables are rebuilt this often
STREAM_TICK_S = 1.0  # 12-18 the page stream looks for news this often (the Grad sniper live card is ~1 s)
BOXDIP_POLL_S = 3  # box dip files checked this often (rebuilt only when they changed)
BOXDIP_REFRESH_S = 30
CHILD_TIMEOUT_S = 240
SUMMARY_FILE = "dashboard-summary.json"
KEEPALIVE_S = 15
SHORTS_POLL_S = 30  # MZF Short Only feed (another Fly app) is read this often
IPO_POLL_S = 120  # 12-16 IPO paper book: syncs once a day, the feed rebuilds every 20 s
SHORTS_TIMEOUT_S = 8
MARKET_POLL_S = 60  # the market monitor's hourly rows (watch.db market_hours) are re-read this often
POOLS_POLL_S = 1   # the pool tracker re-assembles rows every second so status / entries / exits are real-time
VAULT_READ_S = 10  # but the public-RPC reserve read (live liq / conf) is gated to this, so we don't hammer the RPC
FEED_BACKLOG = 60  # fills sent when a page connects
COOKIE = "tb_dash"


def token() -> str:
    return os.environ.get("DASHBOARD_TOKEN", "")


def _cookies(headers) -> dict:
    out: dict = {}
    for part in (headers.get("Cookie") or "").split(";"):
        name, _, value = part.strip().partition("=")
        if name:
            out[name] = value
    return out


def authorised(headers, query: dict, cfg=None) -> bool:
    """True when the request carries a valid session: a passkey session cookie, or the
    break-glass token as ?key= or in the dashboard cookie."""
    cookies = _cookies(headers)
    secret = token()
    if secret:
        given = (query.get("key") or [""])[0] or cookies.get(COOKIE, "")
        if given and hmac.compare_digest(given, secret):
            return True
    if cfg is not None:
        from tradingbot import dashpasskey
        sess = cookies.get(dashpasskey.SESS_COOKIE, "")
        if sess and dashpasskey.valid_session(cfg, sess):
            return True
    return False


def fills_after(journal, after_id: int, limit: int = 200) -> list[dict]:
    """Buys and sells of running books with id > after_id, oldest first (archived books, `name@id`, left out)."""
    rows = journal.query(
        "SELECT f.id, f.ts, f.side, f.usd, f.reason, p.strategy, p.symbol, p.token, p.cost_usd, p.realized_usd, "
        "p.closed_at, p.opened_at FROM fills f JOIN positions p ON p.id=f.position_id "
        "WHERE f.id > ? AND instr(p.strategy, '@') = 0 ORDER BY f.id LIMIT ?", (after_id, limit))
    out = []
    for r in rows:
        ret = None
        if r["side"] == "sell" and r["closed_at"] and r["cost_usd"]:
            ret = round(100 * (r["realized_usd"] / r["cost_usd"] - 1), 1)
        out.append({"id": r["id"], "ts": r["ts"], "side": r["side"], "book": r["strategy"],
                    "symbol": r["symbol"] or (r["token"] or "")[:6], "token": r["token"],
                    "usd": round(r["usd"] or 0.0, 2), "reason": r["reason"], "ret_pct": ret,
                    "held_s": round(r["ts"] - r["opened_at"]) if r["side"] == "sell" and r["opened_at"] else None})
    return out


def last_fills(journal: Journal, n: int = FEED_BACKLOG) -> list[dict]:
    top = journal.query("SELECT MAX(id) AS m FROM fills")
    newest = top[0]["m"] if top and top[0]["m"] is not None else 0
    return fills_after(journal, max(0, newest - 5 * n), 5 * n)[-n:]


def _feint_row(r) -> dict:
    try:
        d = json.loads(r["detail"] or "{}")
    except (ValueError, TypeError):
        d = {}
    return {"id": r["id"], "ts": r["ts"], "book": r["strategy"], "token": r["token"],
            "verdict": d.get("verdict"), "note": d.get("note") or "", "pool": d.get("pool"),
            "sol_before": d.get("sol_before"), "sol_after": d.get("sol_after")}


def feints_after(journal, after_id: int, limit: int = 300) -> list[dict]:
    """The launch canary's feint probes (events kind `canary_feint`) with id > after_id, oldest first."""
    rows = journal.query("SELECT id, ts, strategy, token, detail FROM events WHERE id > ? AND kind='canary_feint' "
                         "ORDER BY id LIMIT ?", (after_id, limit))
    return [_feint_row(r) for r in rows]


def last_feints(journal, n: int = 300) -> list[dict]:
    rows = journal.query("SELECT id, ts, strategy, token, detail FROM events WHERE kind='canary_feint' "
                         "ORDER BY id DESC LIMIT ?", (n,))
    return [_feint_row(r) for r in reversed(rows)]


def canary_switch(journal, action: str) -> dict:
    """Flip the real-money launch canary's kill switch from the dashboard. It writes the SAME state the canary-stop /
    canary-start CLI writes; the engine reads it on its next pass (no fly/SSH needed). 'stop' halts every canary buy
    and feint at once (open positions still sell at their pool minute); 'start' clears the halt."""
    from tradingbot.engine import CANARY_ALLOW, CANARY_HALT, CANARY_ABORT_ALL
    if action == "stop":
        journal.set_state(CANARY_HALT, repr(time.time()))
        return {"halted": True, "msg": "Canary halted: no new buys or feints."}
    if action == "start":
        journal.execute("DELETE FROM state WHERE key IN (?, ?, ?)", (CANARY_HALT, CANARY_ALLOW, CANARY_ABORT_ALL))
        return {"halted": False, "msg": "Canary kill switch cleared: buys and feints resume."}
    raise ValueError(f"unknown canary action {action!r}")


def canary_abort(journal, mint) -> dict:
    """Abort one canary pool from the dashboard at ANY stage: the engine sells any open position on its next pass (1s
    monitor) AND cancels any pending probe / survivor-wait / gate / survival-gap entry on that pool, so no money commits.
    Writes the mint into the CANARY_ABORT state list the engine reads each pass. Per-pool, unlike the kill switch (which
    only stops new buys)."""
    from tradingbot.engine import CANARY_ABORT
    if not mint or not isinstance(mint, str):
        return {"ok": False, "msg": "No token mint given."}
    try:
        cur = json.loads(journal.get_state(CANARY_ABORT) or "[]")
        if not isinstance(cur, list):
            cur = []
    except Exception:  # noqa: BLE001
        cur = []
    if mint not in cur:
        cur.append(mint)
    journal.set_state(CANARY_ABORT, json.dumps(cur[-500:]))  # keep the list bounded (dead pools stay aborted)
    return {"ok": True, "msg": f"Aborting {mint[:8]}: selling any open position now and cancelling any pending entry."}


def canary_abort_all(journal) -> dict:
    """Abort EVERYTHING now (Pools-tab header button): set the kill switch so no new probe / buy fires, AND on the
    engine's next pass sell every open canary position and cancel every pending probe / survivor-wait / gate / survival
    gap / hold-round / re-entry on every pool, plus any queued manual Enter. The global equivalent of per-pool Abort;
    cleared when the canary is started again."""
    from tradingbot.engine import CANARY_HALT, CANARY_ABORT_ALL
    journal.set_state(CANARY_HALT, repr(time.time()))
    journal.set_state(CANARY_ABORT_ALL, repr(time.time()))
    return {"ok": True, "msg": "Aborting everything: kill switch on; selling all open positions and cancelling all "
                               "pending probes / entries on the next pass."}


def canary_enter(journal, mint, pool=None, usd=None, tp_pct=None, hold_s=None, name=None, sol_before=None) -> dict:
    """Queue a REAL manual entry on a tracked pool from the dashboard (the "Enter" button): the engine fires it on its
    next 1s pass with the typed size, a reserve-priced take-profit and an optional hold-time backstop. Writes a request
    into the CANARY_ENTER state list. Real money -- the honeypot sim + the pre-buy liquidity check still gate it, and
    the position shows on the tracker with an Abort button; but it bypasses the auto-prober's halt / max-open."""
    from tradingbot.engine import CANARY_ENTER
    if not mint or not isinstance(mint, str):
        return {"ok": False, "msg": "No token mint given."}
    try:
        size = float(usd)
        tp = float(tp_pct)
        hold = float(hold_s) if hold_s not in (None, "") else None
    except (TypeError, ValueError):
        return {"ok": False, "msg": "Size and take-profit must be numbers."}
    if size <= 0:
        return {"ok": False, "msg": "Size must be more than $0."}
    if tp <= 0:
        return {"ok": False, "msg": "Take-profit must be more than 0%."}
    if hold is not None and hold <= 0:
        return {"ok": False, "msg": "Hold time must be more than 0 seconds (leave blank for no hold)."}
    try:
        cur = json.loads(journal.get_state(CANARY_ENTER) or "[]")
        if not isinstance(cur, list):
            cur = []
    except Exception:  # noqa: BLE001
        cur = []
    cur = [r for r in cur if isinstance(r, dict) and r.get("mint") != mint]  # one pending request per mint
    cur.append({"mint": mint, "pool": pool, "usd": size, "tp_pct": tp,
                "hold_s": hold, "name": name, "sol_before": sol_before})
    journal.set_state(CANARY_ENTER, json.dumps(cur[-100:]))
    held = f", hold {hold:.0f}s" if hold else ""
    return {"ok": True, "msg": f"Entering {mint[:8]}: ${size:,.2f}, TP +{tp:.0f}%{held}. The engine fires on its next pass."}


def _probe_detail(r) -> dict:
    try:
        return json.loads(r["detail"] or "{}")
    except (ValueError, TypeError):
        return {}


def probe_summary(journal, n: int = 500) -> dict:
    """Readout of the 1-slot probe measurement run: how many pools we probed, and of those watched out to the window,
    how many rugged (we tripped and dodged) vs survived (a pool to enter), plus the trip rate and the recent probes."""
    probes = journal.query("SELECT id, ts, token, detail FROM events WHERE kind='canary_probe' ORDER BY id DESC LIMIT ?",
                           (n,))
    verdicts = journal.query("SELECT token, detail FROM events WHERE kind='canary_probe_verdict' ORDER BY id DESC "
                             "LIMIT ?", (n,))
    # probe verdict per token (newest first), so a survival read is only honoured for a probe that COMMITTED money.
    pverdict: dict = {}
    for r in probes:
        pverdict.setdefault(r["token"], _probe_detail(r).get("verdict"))
    committed = {"ok", "trapped"}
    vd: dict = {}
    for r in verdicts:
        if pverdict.get(r["token"]) in committed:  # ignore a stale survivor/rugger read on a honeypot/skipped probe
            vd.setdefault(r["token"], _probe_detail(r))  # newest verdict per token
    counts = {"rugger": 0, "survivor": 0, "unknown": 0}
    for d in vd.values():
        counts[d.get("verdict", "unknown")] = counts.get(d.get("verdict", "unknown"), 0) + 1
    decided = counts["rugger"] + counts["survivor"]
    # blind-fire measurement: of the probes that fired the sell blind (not the observe-lag path), how many reverted
    # (needed the confirmed fallback) and how many landed at each slot gap -- so the extra speed can be weighed.
    blind = [_probe_detail(r) for r in probes if _probe_detail(r).get("blind")]
    blind_reverted = sum(1 for d in blind if d.get("blind_reverted"))
    gaps = [d["slot_gap"] for d in blind if d.get("slot_gap") is not None and not d.get("used_fallback")]
    # gap distribution for tuning launch_canary_probe_delay_s: gap 1 is the sweet spot (lands before the earliest
    # ~slot-2 pull), gap 0 is a free/safe same-block round trip, gap >= 2 risks the sell colliding with a pull and
    # trapping the stake -- so aim for gap 1, tolerate 0, and drive gap2_rate to ~0 (bias the delay LOW).
    gap_dist = {"0": 0, "1": 0, "2": 0, "3+": 0}
    for g in gaps:
        gap_dist["3+" if g >= 3 else str(g)] += 1
    gap2_rate = round(sum(1 for g in gaps if g >= 2) / len(gaps), 3) if gaps else None
    recent = []
    for r in probes[:60]:
        d, v = _probe_detail(r), vd.get(r["token"], {})
        sent = d.get("verdict") not in ("honeypot", "skipped", None)  # did a buy actually broadcast?
        recent.append({"ts": r["ts"], "token": r["token"], "pool": d.get("pool"), "probe": d.get("verdict"),
                       "sent": sent, "wallet": d.get("wallet_addr"),
                       "slot_gap": d.get("slot_gap"), "recovered_sol": d.get("recovered_sol"),
                       "blind_reverted": d.get("blind_reverted"), "used_fallback": d.get("used_fallback"),
                       "watch": v.get("verdict") if sent else None})
    probed_tokens = {r["token"] for r in probes}
    return {"probes": len(probes), "decided": decided, "pending": max(0, len(probed_tokens) - len(vd)),
            "rugger": counts["rugger"], "survivor": counts["survivor"], "unknown": counts.get("unknown", 0),
            "trip_rate": round(counts["rugger"] / decided, 3) if decided else None,
            "blind": len(blind), "blind_reverted": blind_reverted,
            "blind_revert_rate": round(blind_reverted / len(blind), 3) if blind else None,
            "blind_median_gap": (sorted(gaps)[len(gaps) // 2] if gaps else None),
            "gap_dist": gap_dist, "gap2_rate": gap2_rate, "gaps_n": len(gaps), "recent": recent,
            "wallet_gate": wallet_gate_summary(journal, n)}


def wallet_gate_summary(journal, n: int = 500) -> dict:
    """Readout of the wallet-pattern entry gate (`canary_entry_gate`, stage 'wallet'): of the survivors it scored,
    how many it RANKED (reason 'ok') vs let through because there was too little history / too sparse a stream
    (fail-open), and of the ranked ones how many it SKIPPED as riskiest-k%. Plus the skip rate and the recent
    decisions with their rank percentile -- the live check that the gate is ranking and not stuck failing open."""
    rows = journal.query("SELECT ts, token, detail FROM events WHERE kind='canary_entry_gate' ORDER BY id DESC LIMIT ?",
                         (n,))
    gates = [(r, _probe_detail(r)) for r in rows]
    gates = [(r, d) for r, d in gates if d.get("stage") == "wallet"]
    ranked = skipped = fail_open = 0
    recent = []
    for r, d in gates:
        if d.get("reason") == "ok":
            ranked += 1
            if not d.get("ok"):
                skipped += 1
        else:
            fail_open += 1
        if len(recent) < 60:
            recent.append({"ts": r["ts"], "token": r["token"], "pool": d.get("pool"), "ok": d.get("ok"),
                           "reason": d.get("reason"), "rank_pct": d.get("rank_pct"), "score": d.get("score")})
    return {"decisions": len(gates), "ranked": ranked, "skipped": skipped, "entered": ranked - skipped,
            "fail_open": fail_open, "skip_rate": round(skipped / ranked, 3) if ranked else None, "recent": recent}


def canary_one(journal) -> dict:
    """Arm exactly one more canary action (the 'Execute one probe' button): the next liquid candidate is probed (or
    bought, if committing), then it waits. Writes the same state as the canary-one CLI; the engine reads it next pass."""
    from tradingbot.engine import CANARY_ALLOW, CANARY_HALT, CANARY_ABORT_ALL
    journal.set_state(CANARY_ALLOW, "1")
    journal.execute("DELETE FROM state WHERE key IN (?, ?)", (CANARY_HALT, CANARY_ABORT_ALL))
    return {"armed": True, "msg": "One probe armed: the next liquid candidate is probed, then it waits."}


def canary_probe_all(journal, cfg=None) -> dict:
    """Run the probe continuously on every liquid pool (the 'Probe every liquid pool' button): clear the
    one-at-a-time allowance and the kill switch, so the engine probes each liquid candidate with no gate.
    This is the same state canary-start writes. Probing every pool also needs `launch_canary_probe` set on
    in the config (that is what routes every liquid pool to the canary); the UI warns when it is off."""
    from tradingbot.engine import CANARY_ALLOW, CANARY_HALT, CANARY_ABORT_ALL
    journal.execute("DELETE FROM state WHERE key IN (?, ?, ?)", (CANARY_HALT, CANARY_ALLOW, CANARY_ABORT_ALL))
    on = bool(getattr(cfg, "launch_canary_probe", False)) if cfg is not None else None
    msg = "Probing every liquid pool: the kill switch and one-at-a-time gate are cleared."
    if on is False:
        msg += " Note: launch_canary_probe is OFF in the config, so no pools will be probed until it is set on and redeployed."
    return {"running": True, "probe_configured": on, "msg": msg}


def probe_smoke(cfg, mint: str, usd=None, pool: str | None = None) -> dict:
    """Run one low-cost real 1-slot probe (buy + next-slot sell) from the dashboard to prove the sell lands on-chain
    before a $25 run. Real money, direct route only; builds the canary executor like the CLI does."""
    from tradingbot import cli, launch_canary
    from tradingbot.config import LIVE_CONFIRM_PHRASE
    from tradingbot.data.jupiter import Jupiter
    if cfg.live_confirm != LIVE_CONFIRM_PHRASE:
        raise ValueError("The probe smoke spends real money; set TB_LIVE_CONFIRM on the machine.")
    if cfg.launch_canary_route != "direct":
        raise ValueError("The 1-slot probe needs the direct route (set Route to direct and redeploy).")
    if not mint:
        raise ValueError("A token mint with a pumpswap pool is required.")
    size = float(usd) if usd else 1.0
    if not 0 < size <= 25:
        raise ValueError("The probe smoke size must be between 0 and 25.")
    ex = cli.canary_executor(cfg, Jupiter(cfg.slippage_bps))
    return launch_canary.probe_smoke(ex, mint, size, pool)


_ROTATE = {"proc": None, "started": 0.0, "args": None}
_ROTATE_LOCK = threading.Lock()
_TOPUP = {"proc": None, "started": 0.0, "args": None}
_TOPUP_LOCK = threading.Lock()
_SWEEP = {"proc": None, "started": 0.0}  # on-demand dust sweep (background `canary-sweep --apply`)
_SWEEP_LOCK = threading.Lock()


def _provision_log(cfg) -> str:
    return os.path.join(os.path.dirname(os.path.abspath(cfg.db_path)), "provision.log")


def _topup_log_path(cfg) -> str:
    return os.path.join(os.path.dirname(os.path.abspath(cfg.db_path)), "topup.log")


def _sweep_log_path(cfg) -> str:
    return os.path.join(os.path.dirname(os.path.abspath(cfg.db_path)), "sweep.log")


def _rotation_running() -> bool:
    with _ROTATE_LOCK:
        p = _ROTATE["proc"]
        return p is not None and p.poll() is None


def canary_topup(cfg, level, wallets) -> dict:
    """Top the canary's trading wallets up to `level` SOL each from the treasury (pulling from the reserve if short),
    as a background `provision --top-up` process on this machine. `wallets` = 'all' or a list of 1-based wallet
    numbers. Additive and safe mid-trade, so the canary is NOT halted. Keys never reach the page (provision prints
    addresses + amounts only); the SOL lands straight on-chain, so no restart is needed."""
    try:
        level = float(level)
    except (TypeError, ValueError):
        raise ValueError("level must be a number")
    if not 0.01 <= level <= 5:
        raise ValueError("level must be between 0.01 and 5 SOL")
    if wallets in (None, "all", "", "ALL"):
        pick, indices = "all", "all"
    else:
        if not isinstance(wallets, (list, tuple)):
            raise ValueError("wallets must be 'all' or a list of wallet numbers")
        try:
            indices = sorted({int(x) for x in wallets})
        except (TypeError, ValueError):
            raise ValueError("wallet numbers must be whole numbers")
        if not indices or not all(1 <= i <= 10 for i in indices):
            raise ValueError("wallet numbers must be between 1 and 10")
        pick = ",".join(str(i) for i in indices)
    if _rotation_running():
        return {"started": False, "msg": "A wallet rotation is running; wait for it to finish before topping up."}
    with _TOPUP_LOCK:
        p = _TOPUP["proc"]
        if p is not None and p.poll() is None:
            return {"started": False, "msg": "A top-up is already running."}
        with open(_topup_log_path(cfg), "w") as fh:
            proc = subprocess.Popen(
                [sys.executable, "-m", "tradingbot", "provision", "--top-up", "--level", str(level),
                 "--pick", pick, "--apply"], stdout=fh, stderr=subprocess.STDOUT,
                env={**os.environ, "TB_DB_PATH": cfg.db_path}, start_new_session=True)
        _TOPUP.update(proc=proc, started=time.time(), args={"level": level, "pick": pick})
    log.info("dashboard: wallet top-up started (level %.3f SOL, wallets %s)", level, pick)
    which = "all trading wallets" if pick == "all" else f"wallets {pick}"
    return {"started": True, "level": level, "pick": pick,
            "msg": f"Topping up {which} to {level} SOL each from the treasury (reserve if short). Watch the log below."}


def topup_log(cfg, lines: int = 400) -> dict:
    """The tail of the running (or last) wallet top-up, for the dashboard to show progress. Addresses + amounts only."""
    with _TOPUP_LOCK:
        p = _TOPUP["proc"]
        running = p is not None and p.poll() is None
        code = None if (p is None or running) else p.returncode
        started, args = _TOPUP["started"], _TOPUP["args"]
    text = ""
    try:
        with open(_topup_log_path(cfg)) as fh:
            text = "".join(fh.readlines()[-lines:])
    except OSError:
        pass
    return {"running": running, "returncode": code, "log": text, "started": started, "args": args}


def canary_sweep(cfg) -> dict:
    """Sweep dust + rent from every canary trading wallet NOW, on demand, as a background `canary-sweep --apply`
    process on this machine -- the same sweep the bot runs hourly (sell each leftover dust balance back into its pool,
    close the emptied token accounts, return the ~0.002 SOL rent each), but immediate so a trade's net balance settles
    without waiting up to an hour. Open positions are never swept (the CLI excludes held mints). Safe mid-trade, so the
    canary is NOT halted. Keys never reach the page (the sweep prints addresses + amounts only)."""
    with _SWEEP_LOCK:
        p = _SWEEP["proc"]
        if p is not None and p.poll() is None:
            return {"started": False, "msg": "A dust sweep is already running."}
        with open(_sweep_log_path(cfg), "w") as fh:
            proc = subprocess.Popen(
                [sys.executable, "-m", "tradingbot", "canary-sweep", "--apply"],
                stdout=fh, stderr=subprocess.STDOUT,
                env={**os.environ, "TB_DB_PATH": cfg.db_path}, start_new_session=True)
        _SWEEP.update(proc=proc, started=time.time())
    log.info("dashboard: dust sweep started (all trading wallets)")
    return {"started": True, "msg": "Sweeping dust + rent from every trading wallet. Watch the log below."}


def sweep_log(cfg, lines: int = 400) -> dict:
    """The tail of the running (or last) dust sweep, for the dashboard to show progress (addresses + amounts only)."""
    with _SWEEP_LOCK:
        p = _SWEEP["proc"]
        running = p is not None and p.poll() is None
        code = None if (p is None or running) else p.returncode
        started = _SWEEP["started"]
    text = ""
    try:
        with open(_sweep_log_path(cfg)) as fh:
            text = "".join(fh.readlines()[-lines:])
    except OSError:
        pass
    return {"running": running, "returncode": code, "log": text, "started": started}


def canary_rotate(journal, cfg, wallets, sol) -> dict:
    """Rotate the canary's trading wallets from the dashboard: halt the canary, then run `provision --apply` as a
    background process on this machine (it sweeps the current wallets + treasury into a fresh treasury, mints
    `wallets` new wallets and funds each with `sol` SOL, topping up from the reserve). Keys never reach the page --
    provision prints only addresses and the plan. The bot must be restarted to trade the new set, then Start."""
    from tradingbot.engine import CANARY_HALT
    try:
        wallets, sol = int(wallets), float(sol)
    except (TypeError, ValueError):
        raise ValueError("wallets must be a whole number and sol a number")
    if not 1 <= wallets <= 10:
        raise ValueError("wallets must be between 1 and 10")
    if not 0.01 <= sol <= 5:
        raise ValueError("sol per wallet must be between 0.01 and 5")
    with _TOPUP_LOCK:
        tp = _TOPUP["proc"]
        if tp is not None and tp.poll() is None:
            return {"started": False, "msg": "A wallet top-up is running; wait for it to finish before rotating."}
    with _ROTATE_LOCK:
        p = _ROTATE["proc"]
        if p is not None and p.poll() is None:
            return {"started": False, "msg": "A wallet rotation is already running."}
        journal.set_state(CANARY_HALT, repr(time.time()))  # stop feints/buys before sweeping the wallets
        with open(_provision_log(cfg), "w") as fh:
            proc = subprocess.Popen(
                [sys.executable, "-m", "tradingbot", "provision", "--wallets", str(wallets), "--sol", str(sol),
                 "--apply"], stdout=fh, stderr=subprocess.STDOUT,
                env={**os.environ, "TB_DB_PATH": cfg.db_path}, start_new_session=True)
        _ROTATE.update(proc=proc, started=time.time(), args={"wallets": wallets, "sol": sol})
    log.info("dashboard: wallet rotation started (%d wallets, %.3f SOL each)", wallets, sol)
    return {"started": True, "wallets": wallets, "sol": sol,
            "msg": (f"Rotating to {wallets} fresh wallets at {sol} SOL each. The canary is halted; restart the bot "
                    "(fly deploy) to trade the new set, then press Start. Watch the log below.")}


_FANOUT_BAL = {"ts": 0.0, "key": None, "sol": {}}
FANOUT_BAL_S = 15  # balance reads for the fan-out panel are cached this long (one getMultipleAccounts per read)
_FANOUT_RECOVER = {"thread": None, "result": None, "started": 0.0}


def _fresh_keys_path(cfg) -> str:
    from tradingbot.execution.rotating import FRESH_KEYS_FILE
    return os.path.join(os.path.dirname(os.path.abspath(cfg.db_path)), FRESH_KEYS_FILE)


def _fanout_balances(addrs: list[str], rpc=None) -> dict:
    key = tuple(addrs)
    if _FANOUT_BAL["key"] == key and time.time() - _FANOUT_BAL["ts"] < FANOUT_BAL_S:
        return _FANOUT_BAL["sol"]
    rpc = rpc or _dash_rpc
    sol = {}
    try:
        for i in range(0, len(addrs), 100):
            chunk = addrs[i:i + 100]
            res = rpc("getMultipleAccounts", [chunk, {"encoding": "base64"}]) or {}
            for a, v in zip(chunk, res.get("value", []) or []):
                sol[a] = round((v["lamports"] / 1e9) if v else 0.0, 6)
    except Exception as exc:  # noqa: BLE001 (show the panel without balances)
        log.warning("dashboard: fan-out balances failed: %s", exc)
        return _FANOUT_BAL["sol"] if _FANOUT_BAL["key"] == key else {}
    _FANOUT_BAL.update(ts=time.time(), key=key, sol=sol)
    return sol


def fanout_status(cfg, journal, rpc=None) -> dict:
    """The sz fan-out panel (Canary settings tab): saved settings vs the sz_fanout preset, whether the running engine
    actually trades the fresh-wallet fan-out (restart needed if not), a readiness checklist, the kill switch, the
    current batch (canary wallet, treasury, 10 wallets: addresses + SOL, never keys), recent canary trades and the
    executor's own event log. Read only."""
    from tradingbot import canary_settings, launch_canary
    from tradingbot import model_book as mb
    from tradingbot.config import LIVE_CONFIRM_PHRASE
    from tradingbot.execution import rotating
    cur = canary_settings.current(cfg)
    want = canary_settings.PRESETS["sz_fanout"]["values"]
    labels = {f["key"]: f["label"] for f in canary_settings.FIELDS}
    diffs = [{"key": k, "label": labels.get(k, k), "now": cur.get(k), "preset": v}
             for k, v in want.items() if k in cur and cur.get(k) != v]
    ex = rotating.ACTIVE_FRESH
    st = ex.status() if ex is not None else None
    if st is None:  # not running here: show the saved batch's addresses so leftover SOL is visible
        try:
            t, keys, funded = rotating._load_batch_file(_fresh_keys_path(cfg))
        except Exception:  # noqa: BLE001
            t, keys, funded = None, [], False
        if t is not None or keys:
            st = {"n": len(keys), "treasury": str(t.pubkey()) if t else None, "wallets": [str(k.pubkey()) for k in keys],
                  "funded": funded, "open": [], "events": [], "saved_only": True}
    reserve = None
    try:
        from tradingbot.provision import Provisioner
        kp = Provisioner()._read_reserve()
        reserve = str(kp.pubkey()) if kp else None
    except Exception:  # noqa: BLE001
        pass
    addrs = [a for a in [reserve] + ([st.get("treasury")] + st.get("wallets", []) if st else []) if a]
    sol = _fanout_balances(addrs, rpc) if addrs else {}
    canary = launch_canary.status(journal, cfg)
    n = int(cur.get("launch_canary_fanout") or 1)
    fund = float(getattr(cfg, "launch_canary_fresh_fund_sol", 0.04))
    need = n * fund * 1.2 + 0.002
    reserve_sol = sol.get(reserve)
    batch_sol = sum(sol.get(a, 0.0) for a in ([st.get("treasury")] + st.get("wallets", []) if st else []) if a)
    running = ex is not None
    trades = journal.query("SELECT id, token, symbol, cost_usd, realized_usd, opened_at, closed_at, exit_reason "
                           "FROM positions WHERE strategy=? ORDER BY id DESC LIMIT 15", (mb.CANARY4,))
    # positions.realized_usd = SALE PROCEEDS (engine adds each sell fill's usd), so P&L = proceeds - cost
    done = journal.query("SELECT COUNT(*) n, COALESCE(SUM(realized_usd - cost_usd),0) pnl, COALESCE(SUM(cost_usd),0) cost "
                         "FROM positions WHERE strategy=? AND closed_at IS NOT NULL", (mb.CANARY4,))[0]
    total = journal.query("SELECT COUNT(*) n FROM positions WHERE strategy=?", (mb.CANARY4,))[0]["n"]
    checks = [
        {"label": "Canary settings valid at boot", "ok": not getattr(cfg, "canary_config_error", ""),
         "detail": getattr(cfg, "canary_config_error", "") and
         f"{cfg.canary_config_error}: canary forced OFF; fix the env/secret and restart"},
        {"label": "Live trading allowed on this machine (TB_LIVE_CONFIRM)", "ok": cfg.live_confirm == LIVE_CONFIRM_PHRASE},
        {"label": "Launch canary book on (TB_LAUNCH_CANARY)", "ok": bool(cfg.launch_canary)},
        {"label": "Settings match the sz fan-out preset", "ok": not diffs,
         "detail": ", ".join(d["label"] for d in diffs[:6]) if diffs else ""},
        {"label": "Running engine trades the fresh-wallet fan-out", "ok": running and (st or {}).get("n") == n,
         "detail": "" if running else "restart (deploy) after applying the preset"},
        {"label": f"Canary wallet holds enough to fund a batch (~{need:.2f} SOL)",
         "ok": reserve_sol is not None and (reserve_sol + batch_sol) >= need,
         "detail": "" if reserve_sol is not None else "balance not read"},
        {"label": "No fan-out position open", "ok": not (st or {}).get("open")},
    ]
    rec = _FANOUT_RECOVER
    rec_running = rec["thread"] is not None and rec["thread"].is_alive()
    return {"settings": {k: cur.get(k) for k in want}, "preset_diffs": diffs, "running": running,
            "batch": st, "reserve": reserve, "sol": sol, "reserve_sol": reserve_sol, "batch_sol": round(batch_sol, 6),
            "need_sol": round(need, 4), "canary": canary, "armed": bool(cfg.launch_canary) and not canary["halted"],
            "ready": all(c["ok"] for c in checks), "checks": checks,
            "run": {"trades": total, "max_trades": cur.get("launch_canary_max_trades"), "closed": done["n"],
                    "pnl": round(done["pnl"], 4), "cost": round(done["cost"], 4)},
            "trades": [{**dict(r), "pnl_usd": (round((r["realized_usd"] or 0) - (r["cost_usd"] or 0), 4)
                                                if r["closed_at"] else None)} for r in trades],
            "recover": {"running": rec_running, "result": rec["result"], "started": rec["started"]}}


def fanout_recover(cfg, journal) -> dict:
    """Sweep the fresh-wallet batch (10 wallets + treasury) back to the canary wallet, in the background. Only while
    the canary is halted and no fan-out position is open, so it never races a trade. Uses the running executor when
    there is one (it holds the batch lock), else the saved batch file."""
    from tradingbot import model_book as mb
    from tradingbot.engine import CANARY_HALT
    from tradingbot.execution import rotating
    if not journal.get_state(CANARY_HALT):
        return {"started": False, "msg": "Stop the canary first (kill switch), then recover."}
    if journal.open_positions(mb.CANARY4):
        return {"started": False, "msg": "A canary position is still open; recover after it sells."}
    rec = _FANOUT_RECOVER
    if rec["thread"] is not None and rec["thread"].is_alive():
        return {"started": False, "msg": "A recovery is already running."}
    ex = rotating.ACTIVE_FRESH

    def run():
        try:
            if ex is not None:
                rec["result"] = ex.recover()
            else:
                from tradingbot.provision import Provisioner
                prov = Provisioner(apply=True)
                reserve = prov._read_reserve()
                if reserve is None:
                    rec["result"] = {"ok": False, "msg": "No canary wallet key on this machine."}
                    return
                rec["result"] = rotating.recover_batch_file(_fresh_keys_path(cfg), prov, reserve)
        except Exception as exc:  # noqa: BLE001
            log.exception("fan-out recover failed")
            rec["result"] = {"ok": False, "msg": f"recover failed: {exc}"}
        _FANOUT_BAL["ts"] = 0.0  # re-read balances on the next poll
    rec.update(result=None, started=time.time(), thread=threading.Thread(target=run, daemon=True, name="fanout-recover"))
    rec["thread"].start()
    log.info("dashboard: fan-out recover started")
    return {"started": True, "msg": "Sweeping the 10 wallets and the treasury back to the canary wallet."}


def bot_restart(journal, confirm: str | None, exit_fn=None, delay: float = 1.5) -> dict:
    """Restart the bot process from the dashboard so restart-bound canary settings (route, fan-out, fresh wallets,
    priority) take effect without a deploy: the process exits and Fly's restart policy ("always", the same path the
    watchdog uses, exit code 1) brings it back with the saved overlay applied. Halts the canary first (press Start again after),
    refused while a canary position is open, and needs confirm == "RESTART"."""
    from tradingbot import model_book as mb
    from tradingbot.engine import CANARY_HALT
    if confirm != "RESTART":
        raise ValueError("type RESTART to confirm")
    open_ = [p for b in mb.CANARY_BOOKS for p in journal.open_positions(b)]
    if open_:
        return {"started": False, "msg": f"{len(open_)} canary position(s) open; restart after they sell."}
    journal.set_state(CANARY_HALT, repr(time.time()))
    fn = exit_fn or os._exit
    log.warning("dashboard: restart requested; exiting in %.1fs for Fly to restart the machine", delay)
    threading.Timer(delay, fn, args=(1,)).start()  # non-zero: an on-failure restart policy restarts it too (exit 0 stays stopped)
    return {"started": True, "msg": "Restarting: the canary is halted and the bot comes back in about a minute with "
                                    "the saved settings. Reload this page, check the panel, then press Start."}


def canary_settings_menu(cfg) -> dict:
    from tradingbot import canary_settings
    cmd = _deploy_command()
    return {**canary_settings.menu(cfg), "overlay": bool(canary_settings.load_overlay(cfg)),
            "deploy_cmd": " ".join(cmd) if cmd else None}


def canary_journey(cfg, body: dict) -> dict:
    """The step-by-step 'trade journey' for the given pending settings (current cfg overlaid with the dashboard's
    live edits), so the operator can confirm the canary is set up the way they want. Read only, never mutates."""
    from tradingbot import canary_settings
    state = {**canary_settings.current(cfg), **(body.get("state") or {})}
    return canary_settings.trade_journey(state)


def canary_settings_update(cfg, journal, body: dict) -> dict:
    """Apply a settings change from the dashboard: a preset, a reset, or a {changes} map. Live fields take effect at
    once (the engine shares this cfg); restart-bound ones are persisted and reported as needing a restart."""
    from tradingbot import canary_settings
    if body.get("reset"):
        canary_settings.reset(cfg)
        return {"reset": True, "values": canary_settings.current(cfg),
                "msg": "Canary settings reset to the deploy (fly.toml) values."}
    if body.get("preset"):
        name = body["preset"]
        if name not in canary_settings.PRESETS:
            raise ValueError(f"unknown preset {name!r}")
        res = canary_settings.apply(cfg, journal, canary_settings.PRESETS[name]["values"])
        res["preset"] = name
        return res
    return canary_settings.apply(cfg, journal, body.get("changes") or {})


_DEPLOY = {"proc": None, "started": 0.0}
_DEPLOY_LOCK = threading.Lock()


def _deploy_command() -> list[str] | None:
    """The command the Deploy button runs: `TB_DEPLOY_CMD` if the operator set it, else `fly deploy --detach` only
    when a fly/flyctl binary is actually on this machine. None = no way to deploy from here (the normal case)."""
    cmd = os.environ.get("TB_DEPLOY_CMD", "").strip()
    if cmd:
        import shlex
        return shlex.split(cmd)
    import shutil
    for exe in ("fly", "flyctl"):
        path = shutil.which(exe)
        if path:
            app = os.environ.get("FLY_APP_NAME") or "supermeme"
            return [path, "deploy", "--detach", "-a", app]
    return None


def _deploy_log_path(cfg) -> str:
    return os.path.join(os.path.dirname(os.path.abspath(cfg.db_path)), "deploy.log")


def fly_deploy(cfg) -> dict:
    """Run the deploy command on this machine (best effort, detached) so it survives the machine being replaced.
    `fly deploy` from inside the machine it replaces is awkward: it needs a fly token + the build context on the
    machine, and the rollout tears this process down, so `--detach` lets flyctl submit and exit. Normally you
    deploy from your Mac (`git pull && fly deploy`)."""
    cmd = _deploy_command()
    if cmd is None:
        return {"started": False, "msg": "No deploy command on this machine. Run `git pull && fly deploy` from your "
                "Mac, or set the TB_DEPLOY_CMD secret (and a fly token) to enable this button."}
    with _DEPLOY_LOCK:
        p = _DEPLOY["proc"]
        if p is not None and p.poll() is None:
            return {"started": False, "msg": "A deploy is already running."}
        with open(_deploy_log_path(cfg), "w") as fh:
            fh.write("$ " + " ".join(cmd) + "\n\n")
            proc = subprocess.Popen(cmd, stdout=fh, stderr=subprocess.STDOUT, start_new_session=True,
                                    cwd=os.environ.get("TB_DEPLOY_DIR") or None, env={**os.environ})
        _DEPLOY.update(proc=proc, started=time.time())
    log.info("dashboard: deploy started (%s)", " ".join(cmd))
    return {"started": True, "cmd": " ".join(cmd),
            "msg": "Deploy started. The machine restarts when it lands, so this page will disconnect — reload in a "
                   "minute or two."}


def deploy_log(cfg, lines: int = 400) -> dict:
    with _DEPLOY_LOCK:
        p = _DEPLOY["proc"]
        running = p is not None and p.poll() is None
        code = None if (p is None or running) else p.returncode
        started = _DEPLOY["started"]
    text = ""
    try:
        with open(_deploy_log_path(cfg)) as fh:
            text = "".join(fh.readlines()[-lines:])
    except OSError:
        pass
    cmd = _deploy_command()
    return {"running": running, "returncode": code, "log": text, "started": started,
            "command": " ".join(cmd) if cmd else None}


def rotate_log(cfg, lines: int = 400) -> dict:
    """The tail of the running (or last) wallet rotation, for the dashboard to show progress. Addresses only."""
    with _ROTATE_LOCK:
        p = _ROTATE["proc"]
        running = p is not None and p.poll() is None
        code = None if (p is None or running) else p.returncode
        started, args = _ROTATE["started"], _ROTATE["args"]
    text = ""
    try:
        with open(_provision_log(cfg)) as fh:
            text = "".join(fh.readlines()[-lines:])
    except OSError:
        pass
    return {"running": running, "returncode": code, "log": text, "started": started, "args": args}


WALLETS_POLL_S = 60  # balances change slowly; the public RPC keeps it off the Helius budget
WALLETS_RPC = os.environ.get("TB_WALLETS_RPC") or "https://api.mainnet-beta.solana.com"


def _solana_rpc(url: str, method: str, params: list, timeout: float = 12.0):
    import httpx
    r = httpx.post(url, json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params}, timeout=timeout)
    r.raise_for_status()
    return r.json().get("result")


def _dash_rpc(method: str, params: list, timeout: float = 12.0):
    """Dashboard chain reads over Helius on the MAIN (paid live) key -- live pool visibility matters as much as trade
    latency, and the public RPC is what rate-limited and made the tracker lag. The reads are cheap (getMultipleAccounts
    is 1 credit / 100 accounts), so they don't dent the live budget. Falls back to the research key, then the public
    RPC, only when the main key is unset or Helius errors."""
    from tradingbot.data import helius
    key = helius.main_key() or helius.research_key()
    if key:
        try:
            return _solana_rpc(f"{helius.RPC_URL}?api-key={key}", method, params, timeout)
        except Exception:  # noqa: BLE001 (fall back to the public RPC)
            pass
    return _solana_rpc(WALLETS_RPC, method, params, timeout)


def wallet_directory(cfg) -> dict:
    """Addresses only (never keys) of the canary's wallets, with roles and labels: the live trading set numbered
    1..n, the treasury, the reserve (the canary wallet that funds top-ups), and an archive of every other address
    the key-free address book has recorded. Balances and tx counts are added from the chain by fetch_wallets."""
    from tradingbot import health
    info = health.canary_wallets(cfg)
    book = (health.address_book() or {}).get("addresses", {}) or {}
    label_of = {a: (e.get("label") or "") for a, e in book.items()}
    created_of = {a: e.get("created") for a, e in book.items()}
    live = [{"n": i, "role": "trading", "address": a, "label": label_of.get(a) or f"wallet-{i}"}
            for i, a in enumerate(info.get("wallets") or [], 1)]
    if info.get("treasury"):
        live.append({"role": "treasury", "address": info["treasury"],
                     "label": label_of.get(info["treasury"]) or "treasury"})
    try:
        from tradingbot.execution.jupiter import read_keypair
        reserve = str(read_keypair(cfg).pubkey())
        live.append({"role": "reserve", "address": reserve, "label": label_of.get(reserve) or "reserve (canary)"})
    except Exception:  # noqa: BLE001 (no reserve key available here: fine)
        pass
    seen = {w["address"] for w in live}
    archive = sorted(({"role": "archive", "address": a, "label": label_of.get(a) or "", "created": created_of.get(a)}
                      for a in book if a not in seen), key=lambda w: (w["label"], w["address"]))
    return {"live": live, "archive": archive, "rotate": info.get("rotate"), "route": info.get("route"),
            "source": info.get("source"), "error": info.get("error")}


def build_summary(journal: Journal, cfg: Config, store=None, now: float | None = None) -> dict:
    """The slow-changing extras the page can't compute from the rows: backtest notes, downtime, last backup.
    (Book tables and launch outcomes are computed in the browser from the streamed rows since 11-05.)"""
    from tradingbot import model_book as mb
    from tradingbot import report
    books = mb.active_books(cfg)
    return {"built_ts": now if now is not None else time.time(),
            "expected": {b: report.EXPECTED.get(b) for b in books},
            "downtime": report.downtime(journal), "last_backup": json.loads(journal.get_state("last_backup") or "null")}


class Dashboard:
    """Keeps the latest summary (rebuilt on its own thread) and serves the stream."""

    def __init__(self, journal: Journal, cfg: Config, store=None, in_child: bool | None = None):
        self.journal, self.cfg, self.store = journal, cfg, store
        # 11-05: built inside the bot, the summary (full report + launch-status, ~1 min of Python) held the
        # GIL and the journal lock every 2 min: scorer decisions started ~40 s late, buys waited 25-50 s.
        # So it runs in its own low-priority process unless the journal is in memory (tests).
        self.in_child = (cfg.db_path != ":memory:") if in_child is None else in_child
        self.summary: dict | None = None
        self.version = 0
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self.live = Live(cfg, journal, store)
        self._external = True  # streams poll for themselves until start() runs the shared poller
        self.shorts: dict | None = None  # MZF Short Only (the shortbook app's feed), refreshed every SHORTS_POLL_S
        self.shorts_ver = 0
        self.drift: dict | None = None  # 12-09 MZFq funding drift paper books (mzfq-drift app feed)
        self.drift_ver = 0
        self.ipo: dict | None = None  # 12-16 MZFq IPO short paper book (mzfq-ipo app feed)
        self.ipo_ver = 0
        self.boxdip: dict | None = None  # 12-11 Hetzner box dip runner (shipped in by dipship.py, boxdip.feed)
        self.boxdip_ver = 0
        self._boxdip_sig = None
        self.boxgrad: dict | None = None  # 12-17 box graduation ride sniper (gradship.py -> boxgrad.feed)
        self.boxgrad_ver = 0
        self._boxgrad_sig = None
        self.market: dict | None = None  # the meme market monitor (market_monitor.payload), every MARKET_POLL_S
        self.market_ver = 0
        self.wallets: dict | None = None  # the canary wallets with chain balances, every WALLETS_POLL_S
        self.wallets_ver = 0
        self.pools: dict | None = None  # the pool tracker (feinted pools + live reserves), every POOLS_POLL_S
        self.pools_ver = 0
        self._last_vaults = 0.0  # last public-RPC reserve read (gated to VAULT_READ_S; rows still refresh every poll)
        # pool -> live reserve path kept between polls. Persisted to /data so a fly deploy does not wipe the early
        # (~60 s) reserve samples: without them a now-old pool's conf_ret / best entry / live peak can never be
        # rebuilt (the confirmation-window price is long gone), so those columns would blank out after every deploy.
        self._pool_paths: dict = self._load_pool_paths()
        self._paths_logged = False  # log the resolved save path once, so /data placement is verifiable in the logs
        self._mdb = None
        # fetch_pools gets its OWN read-only connections (journal + watch.db): its 1 s full-history scans must not
        # serialize on self.live's shared connection, which the SSE stream threads read every POLL_S. The contention
        # stalled the live `pools` push, so a new probe only appeared after a page refresh.
        self._pjdb = None
        self._pwdb = None

    def _pool_paths_file(self) -> str | None:
        if self.cfg.db_path == ":memory:":
            return None  # tests: no disk
        return os.path.join(os.path.dirname(os.path.abspath(self.cfg.db_path)), "pool_paths.json")

    def _load_pool_paths(self) -> dict:
        path = self._pool_paths_file()
        if not path or not os.path.exists(path):
            if path:
                log.info("dashboard: no pool paths to restore at %s (fresh)", path)
            return {}
        try:
            with open(path) as fh:
                raw = json.load(fh)
            out = {}
            for pool, p in raw.items():
                if not isinstance(p, dict):
                    continue
                cb = p.get("conf_by")
                if isinstance(cb, dict):  # JSON stringifies int keys; hold_curve looks them up as ints
                    p["conf_by"] = {int(k): v for k, v in cb.items()}
                out[pool] = p
            log.info("dashboard: restored %d pool paths from %s", len(out), path)
            return out
        except Exception as exc:  # noqa: BLE001 (a corrupt file must never stop the dashboard)
            log.warning("dashboard: could not load pool paths from %s: %s", path, exc)
            return {}

    def _save_pool_paths(self) -> None:
        path = self._pool_paths_file()
        if not path:
            return
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)  # /data exists on Fly; belt-and-suspenders
            tmp = path + ".tmp"
            with open(tmp, "w") as fh:
                json.dump(self._pool_paths, fh)
            os.replace(tmp, path)  # atomic: a deploy mid-write never leaves a half file
            if not self._paths_logged:  # confirm /data placement in the logs the first time it lands
                log.info("dashboard: persisting %d pool paths to %s", len(self._pool_paths), path)
                self._paths_logged = True
        except Exception as exc:  # noqa: BLE001
            log.warning("dashboard: could not save pool paths to %s: %s", path, exc)

    def _build_in_child(self) -> dict:
        path = os.path.join(os.path.dirname(os.path.abspath(self.cfg.db_path)), SUMMARY_FILE)

        def low_priority():
            try:
                os.nice(19)
                with open("/proc/self/oom_score_adj", "w") as fh:
                    fh.write("1000")
            except OSError:
                pass
        res = subprocess.run([sys.executable, "-m", "tradingbot", "dashboard-summary", path],
                             env={**os.environ, "TB_DB_PATH": self.cfg.db_path},
                             preexec_fn=low_priority, timeout=CHILD_TIMEOUT_S,
                             stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        if res.returncode != 0:
            raise RuntimeError(f"child exited {res.returncode}: {res.stderr.decode(errors='replace')[-300:]}")
        with open(path) as fh:
            return json.load(fh)

    def refresh(self) -> None:
        try:
            summary = (self._build_in_child() if self.in_child
                       else build_summary(self.journal, self.cfg, self.store))
        except Exception:  # noqa: BLE001 (keep the last good summary)
            log.exception("dashboard summary failed")
            return
        with self._lock:
            self.summary, self.version = summary, self.version + 1

    def start(self) -> "Dashboard":
        def loop():
            while True:
                self.refresh()
                if self._stop.wait(SUMMARY_S):
                    return
        def live_loop():
            while not self._stop.is_set():
                self.live.poll()
                self._stop.wait(POLL_S)

        def shorts_loop():
            while not self._stop.is_set():
                self.fetch_shorts()
                self._stop.wait(SHORTS_POLL_S)

        def drift_loop():
            while not self._stop.is_set():
                self.fetch_drift()
                self._stop.wait(SHORTS_POLL_S)
        def ipo_loop():
            while not self._stop.is_set():
                self.fetch_ipo()
                self._stop.wait(IPO_POLL_S)
        def boxdip_loop():
            while not self._stop.is_set():
                try:
                    self.fetch_boxdip()
                except Exception as exc:  # noqa: BLE001 (display only: never take the dashboard down)
                    log.warning("dashboard: box dip feed failed: %s", exc)
                try:
                    self.fetch_boxgrad()
                except Exception as exc:  # noqa: BLE001
                    log.warning("dashboard: box grad feed failed: %s", exc)
                self._stop.wait(BOXDIP_POLL_S)
        def market_loop():
            while not self._stop.is_set():
                self.fetch_market()
                self._stop.wait(MARKET_POLL_S)
        def wallets_loop():
            while not self._stop.is_set():
                self.fetch_wallets()
                self._stop.wait(WALLETS_POLL_S)
        def pools_loop():
            while not self._stop.is_set():
                self.fetch_pools()
                self._stop.wait(POOLS_POLL_S)
        self._external = False
        if self.cfg.market_monitor and self.store is not None:
            threading.Thread(target=market_loop, name="dashboard-market", daemon=True).start()
        if self.cfg.launch_canary or self.cfg.launch_fast_canary:
            threading.Thread(target=wallets_loop, name="dashboard-wallets", daemon=True).start()
            threading.Thread(target=pools_loop, name="dashboard-pools", daemon=True).start()
        threading.Thread(target=loop, name="dashboard", daemon=True).start()
        threading.Thread(target=live_loop, name="dashboard-live", daemon=True).start()
        if self.cfg.shortbook_feed_url:
            threading.Thread(target=shorts_loop, name="dashboard-shorts", daemon=True).start()
        if self.cfg.drift_feed_url:
            threading.Thread(target=drift_loop, name="dashboard-drift", daemon=True).start()
        if self.cfg.ipo_feed_url:
            threading.Thread(target=ipo_loop, name="dashboard-ipo", daemon=True).start()
        threading.Thread(target=boxdip_loop, name="dashboard-boxdip", daemon=True).start()
        return self

    def fetch_boxdip(self, now: float | None = None) -> None:
        """12-11 box dip runner: rebuild the payload from <db dir>/boxdip/ when the shipped files changed, and at
        least every BOXDIP_REFRESH_S so the page's 'last heard from the box' age keeps moving."""
        from tradingbot import boxdip
        d = boxdip.data_dir(self.cfg)
        sig = []
        for f in ("fires.jsonl", "trades.jsonl", "log.txt", "meta.json", "capital.jsonl"):
            try:
                st = os.stat(os.path.join(d, f))
                sig.append((st.st_size, st.st_mtime))
            except OSError:
                sig.append(None)
        now = time.time() if now is None else now
        if sig == self._boxdip_sig and self.boxdip is not None and now - self.boxdip.get("built_ts", 0) < BOXDIP_REFRESH_S:
            return
        data = {**boxdip.feed(d, now=now), "enabled": bool(boxdip.token())}
        with self._lock:
            self.boxdip, self.boxdip_ver, self._boxdip_sig = data, self.boxdip_ver + 1, sig

    def fetch_boxgrad(self, now: float | None = None) -> None:
        """12-17 box graduation ride sniper: rebuild from <db dir>/boxgrad/ when the shipped files changed (and every
        BOXDIP_REFRESH_S so the 'last heard' age moves)."""
        from tradingbot import boxgrad
        d = boxgrad.data_dir(self.cfg)
        sig = []
        for f in ("trades.jsonl", "events.jsonl", "log.txt", "meta.json"):
            try:
                st = os.stat(os.path.join(d, f))
                sig.append((st.st_size, st.st_mtime))
            except OSError:
                sig.append(None)
        now = time.time() if now is None else now
        if sig == self._boxgrad_sig and self.boxgrad is not None and now - self.boxgrad.get("built_ts", 0) < BOXDIP_REFRESH_S:
            return
        data = {**boxgrad.feed(d, now=now), "enabled": bool(boxgrad.token())}
        with self._lock:
            self.boxgrad, self.boxgrad_ver, self._boxgrad_sig = data, self.boxgrad_ver + 1, sig

    def fetch_drift(self, get=None) -> None:
        """MZFq funding drift paper books: the mzfq-drift app's read-only feed (`trader.py serve`) over Fly's private
        network. A failure keeps the last good data and marks it stale."""
        url = self.cfg.drift_feed_url
        if not url:
            return
        if get is None:
            def get(u):
                import httpx
                resp = httpx.get(u, timeout=SHORTS_TIMEOUT_S)
                resp.raise_for_status()
                return resp.json()
        try:
            data = {**get(url), "fetched_ts": time.time(), "stale": False}
        except Exception as exc:  # noqa: BLE001 (another app: may be stopped or restarting)
            log.warning("dashboard: drift feed %s failed: %s", url, exc)
            data = {**(self.drift or {}), "stale": True, "error": f"{type(exc).__name__}: {str(exc)[:120]}"}
        with self._lock:
            self.drift, self.drift_ver = data, self.drift_ver + 1

    def fetch_ipo(self, get=None) -> None:
        """12-16 MZFq IPO short paper book: the mzfq-ipo app's read-only feed (`ipo_paper.py run`) over Fly's private
        network. A failure keeps the last good data and marks it stale."""
        url = self.cfg.ipo_feed_url
        if not url:
            return
        if get is None:
            def get(u):
                import httpx
                resp = httpx.get(u, timeout=SHORTS_TIMEOUT_S)
                resp.raise_for_status()
                return resp.json()
        try:
            data = {**get(url), "fetched_ts": time.time(), "stale": False}
        except Exception as exc:  # noqa: BLE001 (another app: may be stopped or restarting)
            log.warning("dashboard: ipo feed %s failed: %s", url, exc)
            data = {**(self.ipo or {}), "stale": True, "error": f"{type(exc).__name__}: {str(exc)[:120]}"}
        with self._lock:
            self.ipo, self.ipo_ver = data, self.ipo_ver + 1

    def fetch_shorts(self, get=None) -> None:
        """MZF Short Only: the shortbook app's read-only feed over Fly's private network. A failure keeps the
        last good data and marks it stale, so the page can say so."""
        url = self.cfg.shortbook_feed_url
        if not url:
            return
        if get is None:
            def get(u):
                import httpx
                resp = httpx.get(u, timeout=SHORTS_TIMEOUT_S)
                resp.raise_for_status()
                return resp.json()

        def one(u, old):
            try:
                return {**get(u), "fetched_ts": time.time(), "stale": False}
            except Exception as exc:  # noqa: BLE001 (the short book is another app: it may be down or redeploying)
                log.warning("dashboard: short book feed %s failed: %s", u, exc)
                return {**(old or {}), "stale": True, "error": f"{type(exc).__name__}: {str(exc)[:120]}"}
        prev = self.shorts or {}
        data = one(url, {k: v for k, v in prev.items() if k != "extra_books"})
        # 12-07: extra paper books (R3), each its own feed, shown on the same tab with a book switch
        extras = {}
        for item in (self.cfg.shortbook_extra_feeds or "").split(","):
            name, _, u = item.partition("=")
            if name.strip() and u.strip():
                extras[name.strip()] = one(u.strip(), (prev.get("extra_books") or {}).get(name.strip()))
        if extras:
            data["extra_books"] = extras
        with self._lock:
            self.shorts, self.shorts_ver = data, self.shorts_ver + 1

    def fetch_market(self) -> None:
        """The market monitor's hourly rows on a read-only connection of its own (an in-memory store in tests)."""
        from tradingbot import flag_tracker
        from tradingbot import market_monitor as mm
        try:
            path = getattr(self.store, "path", None)
            if path and path != ":memory:":
                if self._mdb is None:
                    self._mdb = Live._open(path)
                query = lambda sql, p: self._mdb.execute(sql, p).fetchall()
            else:
                query = self.store.query
            now = time.time()
            data = mm.payload(mm.read(query, 0.0), now, since=self.cfg.market_monitor_since,
                              flags=mm.read_flags(query), status=mm.read_status(query),
                              tracker=flag_tracker.read(query))
        except Exception:  # noqa: BLE001 (keep the last good data)
            log.exception("dashboard: market monitor read failed")
            return
        with self._lock:
            self.market, self.market_ver = data, self.market_ver + 1

    def fetch_wallets(self, rpc=None) -> None:
        """Add SOL balances (one getMultipleAccounts for every address) and tx counts (getSignaturesForAddress for
        the live set only, to bound the calls) to the wallet directory, over the public RPC so no Helius credits are
        spent. A failure keeps the last good data and marks it stale."""
        rpc = rpc or (lambda m, p: _dash_rpc(m, p))
        try:
            d = wallet_directory(self.cfg)
            addrs = [w["address"] for w in d["live"] + d["archive"]]
            sol = {}
            for i in range(0, len(addrs), 100):
                chunk = addrs[i:i + 100]
                res = rpc("getMultipleAccounts", [chunk, {"encoding": "base64"}]) or {}
                for a, v in zip(chunk, res.get("value", []) or []):
                    sol[a] = (v["lamports"] / 1e9) if v else 0.0
            for w in d["live"] + d["archive"]:
                w["sol"] = round(sol.get(w["address"], 0.0), 6)
            for w in d["live"]:  # tx count only for the live set (one call each), newest 1000
                try:
                    sigs = rpc("getSignaturesForAddress", [w["address"], {"limit": 1000}])
                    w["txs"] = len(sigs) if isinstance(sigs, list) else None
                except Exception:  # noqa: BLE001 (a per-wallet read may be rate-limited)
                    w["txs"] = None
            d["trading_sol"] = round(sum(w.get("sol") or 0 for w in d["live"] if w["role"] == "trading"), 6)
            d["wallets"] = sum(1 for w in d["live"] if w["role"] == "trading")
            d.update(fetched_ts=time.time(), stale=False)
        except Exception as exc:  # noqa: BLE001 (keep the last good data; the public RPC can be slow)
            log.warning("dashboard: wallet balances failed: %s", exc)
            d = {**(self.wallets or {"live": [], "archive": []}), "stale": True,
                 "error": f"{type(exc).__name__}: {str(exc)[:120]}"}
        with self._lock:
            self.wallets, self.wallets_ver = d, self.wallets_ver + 1

    def fetch_pools(self, rpc=None) -> None:
        """The pool tracker: every pool the canary has feinted, joined to the scorer's lifecycle row, plus a live
        reserve read for pools still young. Reads feints from the journal and the scorer rows from watch.db on the
        Live poller's read-only connections, and the reserves over the public RPC (no Helius credits). Keeps the
        last good data and marks it stale on a failure."""
        from tradingbot import pool_tracker as pt
        rpc = rpc or (lambda m, p: _dash_rpc(m, p))
        try:
            now = time.time()
            # The tracker keeps every probed pool forever (no data loss): feints come from the probe events only
            # (bounded to actual probes), and scorer rows are fetched BY those pools (indexed PK), so neither read
            # scans the whole watch_launch_live table however long history grows. The reserve path (the one
            # reconstructable-only piece) is persisted to /data and never dropped by age below.
            # Dedicated read-only connections (opened once, reused on the single dashboard-pools thread) so these
            # four full-history scans a second never block the SSE stream / live-poller reads on self.live.
            jpath = self.cfg.db_path
            if jpath and jpath != ":memory:":
                if self._pjdb is None:
                    self._pjdb = Live._open(jpath)
                jq = lambda sql, p=(): self._pjdb.execute(sql, p).fetchall()
            else:
                jq = self.live._q
            wpath = getattr(self.store, "path", None)
            if wpath and wpath != ":memory:" and os.path.exists(wpath):
                if self._pwdb is None:
                    self._pwdb = Live._open(wpath)
                wq = lambda sql, p=(): self._pwdb.execute(sql, p).fetchall()
            elif self.live.wdb is not None:
                wq = lambda sql, p=(): self.live.wdb.execute(sql, p).fetchall()
            else:
                wq = lambda sql, p=(): []
            feints = pt.feint_pools(jq, 0.0)
            scorer = pt.scorer_rows(wq, 0.0, pools=list(feints))
            # the two-stage lifecycle (gates, probe2, entries, re-entry verdict) and the REAL canary trades, so the
            # pool tracker shows the whole journey -- the probe entries, the actual entry/exit and the % we banked.
            stages = pt.lifecycle(jq, 0.0)
            real = pt.real_trades(jq, [f.get("mint") for f in feints.values() if f.get("mint")])
            costs = pt.probe_costs(jq, 0.0)  # fees/dust spent probing each pool
            su = pt._sol_usd(wq)
            # The live reserve read is BEST-EFFORT: a slow / rate-limited public RPC must never hide the pools
            # themselves (feints + probes come from the journal + watch.db, no RPC) -- it only fills the live liq /
            # conf / best-entry columns. Before this, a thrown read failed the whole poll, so the tab froze on stale
            # rows while new probes never appeared (the CLI --no-live and the probe card kept working).
            live_ok = True
            # The rows re-assemble every poll (POOLS_POLL_S, cheap journal + watch.db reads) so status, entries, exits
            # and scorer-flagged pulls appear in near-real-time. The reserve read (public RPC) is gated to VAULT_READ_S
            # so a fast poll doesn't hammer the RPC; between reads the last reserve path (live liq / conf) is reused.
            try:
                young = [scorer[pl] for pl in feints
                         if scorer.get(pl) and scorer[pl].get("create_ts")
                         and now - scorer[pl]["create_ts"] <= pt.YOUNG_MAX_AGE_S and not scorer[pl].get("pulled_ts")]
                if young and now - self._last_vaults >= VAULT_READ_S:
                    v = pt.read_vaults(rpc, young)
                    for pl, (sol, tok) in v.items():
                        s = scorer[pl]
                        self._pool_paths[pl] = pt.update_path(self._pool_paths.get(pl), now, s["create_ts"],
                                                              feints[pl]["feint_ts"], sol, tok, su, s.get("exit_px"))
                    self._last_vaults = now
            except Exception as exc:  # noqa: BLE001 (the public RPC can be slow / rate-limited)
                live_ok = False
                log.warning("dashboard: pool tracker live reserve read failed (pools still shown): %s", exc)
            # Paths persist FOREVER so no data is lost (the ~20s reserve samples in the first hour can never be
            # re-fetched once the confirmation-window price is gone). For a pool past the live-sampling window, KEEP
            # its finalized scalars (peak/live/conf/opt/hold curve -- all final by minute 6) and only clear the big
            # pts sample list to bound RAM; the scalars are tiny, so the /data file grows slowly. A path with no probe
            # event at all (should not happen) is dropped as an orphan. Before this, the whole path was dropped at
            # ~1.5h, so a 2h+ survivor blanked out its peak / live / $25-@-m6 / conf columns.
            aged = now - pt.YOUNG_MAX_AGE_S
            for pl in list(self._pool_paths):
                if pl not in feints:
                    self._pool_paths.pop(pl, None)  # orphan: a path with no probe event
                elif scorer.get(pl) and (scorer[pl].get("create_ts") or 0) < aged and self._pool_paths[pl].get("pts"):
                    self._pool_paths[pl]["pts"] = []  # past live sampling: finalized scalars stay, drop the samples
            rows = pt.assemble(feints, scorer, su, self._pool_paths, now, stages=stages, real=real, costs=costs)
            data = {"rows": rows[:200], "summary": pt.summary(rows), "sol_usd": su,
                    "fetched_ts": now, "stale": False, "live_read_ok": live_ok}
        except Exception as exc:  # noqa: BLE001 (keep the last good data; the public RPC can be slow)
            log.warning("dashboard: pool tracker failed: %s", exc)
            data = {**(self.pools or {"rows": [], "summary": {}}), "stale": True,
                    "error": f"{type(exc).__name__}: {str(exc)[:120]}"}
        finally:
            # persist to /data on EVERY poll, even when the live read / assemble above threw: a slow or rate-limited
            # public RPC must never stop the reserve samples reaching disk, or a fly deploy wipes them.
            self._save_pool_paths()
        with self._lock:
            self.pools, self.pools_ver = data, self.pools_ver + 1

    def current(self) -> tuple[int, dict | None]:
        with self._lock:
            return self.version, self.summary

    def stream(self, write, stop: threading.Event | None = None) -> None:
        """Write server-sent events to `write(bytes)` until it raises (the page closed) or `stop` is set.

        `init` (every position of the running books + the scorer's pools of the last day), `summary` (the
        slow extras), `backlog` (recent fills), then every POLL_S: `delta` (rows that changed), `fill` (new
        buys and sells) and `summary` when rebuilt. The page computes the tables from the rows, so they move
        with every trade. All of it comes from the shared `Live` poller: a page costs no database reads."""
        def send(event: str, data) -> None:
            write(f"event: {event}\ndata: {json.dumps(data, separators=(',', ':'))}\n\n".encode())

        stop = stop or threading.Event()
        live = self.live
        if live.ver == 0:
            live.poll()
        ver, init = live.snapshot()
        send("init", init)
        version, summary = self.current()
        if summary is not None:
            send("summary", summary)
        backlog = live.fills[-FEED_BACKLOG:]
        send("backlog", backlog)
        send("feintlog", live.feints)
        last_feint = live.feints[-1]["id"] if live.feints else live.last_feint
        shorts_ver = 0
        if self.cfg.shortbook_feed_url and self.shorts is not None:
            send("shorts", self.shorts)
            shorts_ver = self.shorts_ver
        drift_ver = 0
        if self.drift is not None:
            send("drift", self.drift)
            drift_ver = self.drift_ver
        ipo_ver = 0
        if self.ipo is not None:
            send("ipo", self.ipo)
            ipo_ver = self.ipo_ver
        boxdip_ver = 0
        if self.boxdip is not None:
            send("boxdip", self.boxdip)
            boxdip_ver = self.boxdip_ver
        boxgrad_ver = 0
        if self.boxgrad is not None:
            send("boxgrad", self.boxgrad)
            boxgrad_ver = self.boxgrad_ver
        from tradingbot import boxgrad as _bg
        gradlive_ver, _gl = _bg.live(_bg.data_dir(self.cfg))
        if _gl is not None:
            send("gradlive", _gl)
        market_ver = 0
        if self.market is not None:
            send("market", self.market)
            market_ver = self.market_ver
        wallets_ver = 0
        if self.wallets is not None:
            send("wallets", self.wallets)
            wallets_ver = self.wallets_ver
        pools_ver = 0
        if self.pools is not None:
            send("pools", self.pools)
            pools_ver = self.pools_ver
        last_fill = backlog[-1]["id"] if backlog else live.last_fill
        quiet = time.time()
        while not stop.is_set():
            if self._external:  # no poller thread (tests, or start() not called): poll here
                live.poll()
            sent = False
            new_ver, delta = live.delta(ver)
            if delta:
                send("delta", delta)
                sent = True
            ver = new_ver
            for f in [f for f in live.fills if f["id"] > last_fill]:
                send("fill", f)
                last_fill = f["id"]
                sent = True
            for ft in [ft for ft in live.feints if ft["id"] > last_feint]:
                send("feint", ft)
                last_feint = ft["id"]
                sent = True
            v, summary = self.current()
            if v != version and summary is not None:
                send("summary", summary)
                version = v
                sent = True
            if self.shorts_ver != shorts_ver and self.shorts is not None:
                send("shorts", self.shorts)
                shorts_ver = self.shorts_ver
                sent = True
            if self.drift_ver != drift_ver and self.drift is not None:
                send("drift", self.drift)
                drift_ver = self.drift_ver
                sent = True
            if self.ipo_ver != ipo_ver and self.ipo is not None:
                send("ipo", self.ipo)
                ipo_ver = self.ipo_ver
                sent = True
            if self.boxdip_ver != boxdip_ver and self.boxdip is not None:
                send("boxdip", self.boxdip)
                boxdip_ver = self.boxdip_ver
                sent = True
            if self.boxgrad_ver != boxgrad_ver and self.boxgrad is not None:
                send("boxgrad", self.boxgrad)
                boxgrad_ver = self.boxgrad_ver
                sent = True
            _v, _gl = _bg.live(_bg.data_dir(self.cfg))
            if _v != gradlive_ver and _gl is not None:
                send("gradlive", _gl)       # 12-18 box gradlive.py snapshot, ~1 s
                gradlive_ver = _v
                sent = True
            if self.market_ver != market_ver and self.market is not None:
                send("market", self.market)
                market_ver = self.market_ver
                sent = True
            if self.wallets_ver != wallets_ver and self.wallets is not None:
                send("wallets", self.wallets)
                wallets_ver = self.wallets_ver
                sent = True
            if self.pools_ver != pools_ver and self.pools is not None:
                send("pools", self.pools)
                pools_ver = self.pools_ver
                sent = True
            if sent:
                quiet = time.time()
            elif time.time() - quiet > KEEPALIVE_S:
                write(b": keep-alive\n\n")
                quiet = time.time()
            stop.wait(min(POLL_S, STREAM_TICK_S))


POS_COLS = ("id", "strategy", "symbol", "token", "cost_usd", "realized_usd", "qty", "entry_price", "opened_at",
            "closed_at", "exit_reason")
LAUNCH_COLS = ("pool", "token_mint", "create_ts", "decided_ts", "liquid", "ret", "status", "pulled_ts", "liq_usd",
               "top2", "top5", "top2h", "top5h", "low_h", "risk_pct", "rw_pct", "rw_low_pct", "rw_low6",
               "rw24_pct", "rw24_low_pct", "rwb_pct", "big_pct")
LAUNCH_KEEP_S = 86400  # the scorer's pools sent to the page (it windows them 1/6/24 h)
STUCK_AFTER_S = 0  # as engine.STUCK_AFTER_S: a position with no route out counts as $0 at once


FAMILIES = (  # book families for the dashboard's family view, in display order
    ("Canary", "real money: launchrw50_sz picks bought for real at a fraction of the twin's band sizes, judged on swap prices against the twin"),
    ("Launch picks", "the second-4 launch scorer's top 2% / 5% picks"),
    ("Low decile", "the history model's bottom 20% (D1-D2), minus the riskiest early pullers"),
    ("Rug-vs-win", "skip the riskiest half by P(rug before the exit) - P(+50% win); study rule, 24 h rule, a size-by-band twin, by-band rules, longer holds in $25-40k pools and the +50% filter held to minute 15 in $40-80k pools"),
    ("Thin band", "only liquid pools under $15k at second 4: every pool / sz's rw50 picks / the band rule, each at $100, $250 (2% of the pool at most) and 2% of the pool"),
    ("Early", "hand-made pools at first sight, out by pool minute 5-7"),
    ("model5", "the 5-minute snapshot model's short-hold books"))


def start_cash(cfg, name: str) -> float:
    """What a book started with: the canary has its own small budget, every other model book the same cash."""
    from tradingbot import model_book as mb
    return cfg.launch_canary_budget_usd if name in mb.CANARY_BOOKS else cfg.model_book_cash_usd


def family_of(name: str) -> str:
    from tradingbot import model_book as mb
    if name in mb.CANARY_BOOKS:
        return "Canary"
    if name in mb.LAUNCH_THIN_CUT:
        return "Thin band"
    if name in mb.LAUNCH_RW_CUT or name in mb.LAUNCH_RW24_CUT or name in mb.LAUNCH_SIZED_CUT or name in mb.LAUNCH_SIZED_DD_CUT or name in mb.LAUNCH_BAND_CUT \
            or name in mb.LAUNCH_HOLD_CUT or name in mb.LAUNCH_BIG_CUT:
        return "Rug-vs-win"
    if name in mb.LAUNCH_LOW_CUT:
        return "Low decile"
    if name in mb.LAUNCH_CUT:
        return "Launch picks"
    if name in mb.EARLY_BOOKS:
        return "Early"
    return "model5"


class Live:
    """Raw rows for the page, polled every POLL_S on read-only connections of their own (never the journal's
    lock, and sqlite releases the GIL while it reads). Each changed row gets a new version number, so every
    open page is sent only what changed since its last version."""

    def __init__(self, cfg: Config, journal: Journal | None = None, store=None):
        from tradingbot import model_book as mb
        self.cfg = cfg
        self.books = list(mb.active_books(cfg))
        self.flag_of = {b: mb.LAUNCH_CUT.get(b) for b in self.books}
        self.canary = set(mb.CANARY_BOOKS)
        self.twin = {b: mb.CANARY_TWIN if b in mb.CANARY_BOOKS else None for b in self.books}
        self.holds = {b: mb.hold_min(cfg, b) for b in self.books}
        self.journal = journal
        self.jdb = self._open(cfg.db_path) if cfg.db_path != ":memory:" else None
        path = getattr(store, "path", None)
        if path and path != ":memory:" and os.path.exists(path):
            self.wdb = self._open(path)
        else:  # in-memory store (tests): its own connection
            self.wdb = getattr(store, "db", None)
        self.lock = threading.Lock()
        self.ver = 0
        self.pos: dict[int, tuple[int, list]] = {}
        self.launch: dict[str, tuple[int, list]] = {}
        self.blocked: dict[tuple, list[float]] = {}
        self.fills: list[dict] = []
        self.last_fill = 0
        self.feints: list[dict] = []
        self.last_feint = 0
        self.last_event = None
        self.health: dict | None = None
        self.health_ver = 0
        self._health_ts = 0.0

    @staticmethod
    def _open(path: str):
        import sqlite3
        db = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=2, check_same_thread=False)
        db.row_factory = sqlite3.Row
        return db

    def _q(self, sql: str, params: tuple = ()) -> list:
        if self.jdb is not None:
            return self.jdb.execute(sql, params).fetchall()
        return self.journal.query(sql, params) if self.journal is not None else []

    def query(self, sql: str, params: tuple = ()) -> list:  # lets fills_after read through this connection
        return self._q(sql, params)

    def _bump(self, table: dict, key, row: list) -> None:
        old = table.get(key)
        if old is None or old[1] != row:
            self.ver += 1
            table[key] = (self.ver, row)

    def poll(self) -> None:
        try:
            with self.lock:
                self._poll_events()
                self._poll_positions()
                self._poll_fills()
                self._poll_feints()
                self._poll_launch()
                if time.time() - self._health_ts > 10 and self.journal is not None:
                    from tradingbot import health
                    h = health.status(self.journal, self.cfg)[1]
                    self._health_ts = time.time()
                    if h != self.health:
                        self.health, self.health_ver = h, self.ver + 1
                        self.ver += 1
        except Exception:  # noqa: BLE001 (a failed read is retried next poll)
            log.exception("dashboard live poll failed")

    def _poll_events(self) -> None:
        if self.last_event is None:  # first pass: the past week's blocked exits, then only new events by id
            top = self._q("SELECT MAX(id) AS m FROM events")
            rows = self._q("SELECT strategy, token, ts FROM events WHERE kind='exit_blocked' AND ts > ?",
                           (time.time() - 7 * 86400,))
            self.last_event = (top[0]["m"] if top else None) or 0
        else:
            rows = self._q("SELECT id, strategy, token, ts FROM events WHERE id > ? AND kind='exit_blocked'",
                           (self.last_event,))
            top = self._q("SELECT MAX(id) AS m FROM events")
            self.last_event = (top[0]["m"] if top else None) or self.last_event
        for r in rows:
            self.blocked.setdefault((r["strategy"], r["token"]), []).append(r["ts"])

    def _blocked_since(self, book: str, token: str, opened: float | None) -> float | None:
        ts = [t for t in self.blocked.get((book, token), ()) if t >= (opened or 0)]
        return min(ts) if ts else None

    def _poll_positions(self) -> None:
        if not self.books:
            return
        marks = ",".join("?" * len(self.books))
        top = max(self.pos) if self.pos else 0
        recent = time.time() - 60
        rows = self._q(f"SELECT {', '.join(POS_COLS)} FROM positions WHERE strategy IN ({marks}) "
                       f"AND (id > ? OR closed_at IS NULL OR closed_at > ?)", (*self.books, top, recent))
        for r in rows:
            row = [r[c] for c in POS_COLS]
            row.append(self._blocked_since(r["strategy"], r["token"], r["opened_at"]) if r["closed_at"] is None
                       else None)
            row.append(self._swap(r["id"]) if r["strategy"] in self.canary else None)
            self._bump(self.pos, r["id"], row)

    def _swap(self, pid: int) -> float | None:
        """The canary's result from its fill prices alone: a 1-cent trade's net result is all fees and rent."""
        from tradingbot.canary_rugs import swap_return
        ret = swap_return(self._q("SELECT side, price, qty FROM fills WHERE position_id=? ORDER BY ts", (pid,)))
        return None if ret is None else round(ret, 5)

    def _poll_fills(self) -> None:
        if not self.fills and not self.last_fill:
            top = self._q("SELECT MAX(id) AS m FROM fills")
            newest = (top[0]["m"] if top else None) or 0
            self.fills = fills_after(self, max(0, newest - 5 * FEED_BACKLOG), 5 * FEED_BACKLOG)[-FEED_BACKLOG:]
            self.last_fill = self.fills[-1]["id"] if self.fills else newest
            return
        new = fills_after(self, self.last_fill)
        if new:
            self.fills = (self.fills + new)[-300:]
            self.last_fill = new[-1]["id"]

    def _poll_feints(self) -> None:
        if not self.last_feint:
            self.feints = last_feints(self, 300)
            if self.feints:
                self.last_feint = self.feints[-1]["id"]
            else:  # no feints yet: start after the newest event so later feints are caught incrementally
                top = self._q("SELECT MAX(id) AS m FROM events")
                self.last_feint = (top[0]["m"] if top else None) or 0
            return
        new = feints_after(self, self.last_feint)
        if new:
            self.feints = (self.feints + new)[-500:]
            self.last_feint = new[-1]["id"]

    def _poll_launch(self) -> None:
        if self.wdb is None:
            return
        from tradingbot import launch_live
        cols = {r[1] for r in self.wdb.execute("PRAGMA table_info(watch_launch_live)")}
        if not cols:
            return
        sel = ", ".join(c if c in cols else f"NULL AS {c}" for c in LAUNCH_COLS)
        rows = self.wdb.execute(f"SELECT {sel} FROM watch_launch_live WHERE decided_ts > ?",
                                (time.time() - LAUNCH_KEEP_S,)).fetchall()
        for r in rows:
            flags = [k for k in ("top2", "top5", "top2h", "top5h") if r[k]]
            for fl in (launch_live.low_flags(r["low_h"], r["risk_pct"]),
                       launch_live.rw_flags(launch_live.rw_low(r), r["rw_pct"], r["rw_low_pct"]),
                       launch_live.rw24_flags(r["low_h"], r["rw24_pct"], r["rw24_low_pct"]),
                       launch_live.band_flags(r["liq_usd"], r["rw_pct"], r["rwb_pct"]),
                       launch_live.big_flags(r["liq_usd"], r["big_pct"]),
                       launch_live.thin_flags(r["liq_usd"], r["rw_pct"], r["rwb_pct"], r["liquid"])):
                flags += [k for k, on in fl.items() if on]
            ret = r["ret"]
            self._bump(self.launch, r["pool"], [r["pool"], r["token_mint"], r["create_ts"], r["decided_ts"],
                                                1 if r["liquid"] else 0, None if ret is None else round(ret, 4),
                                                r["status"], r["pulled_ts"], r["liq_usd"], flags])
        cut = time.time() - LAUNCH_KEEP_S - 3600
        for k in [k for k, (_, row) in self.launch.items() if (row[3] or 0) < cut]:
            del self.launch[k]

    def snapshot(self) -> tuple[int, dict]:
        with self.lock:
            return self.ver, {
                "now": time.time(), "cash": self.cfg.model_book_cash_usd, "stuck_after_s": STUCK_AFTER_S,
                "shorts_enabled": bool(self.cfg.shortbook_feed_url),
                "drift_enabled": bool(self.cfg.drift_feed_url),
                "ipo_enabled": bool(self.cfg.ipo_feed_url),
                "market_enabled": bool(self.cfg.market_monitor),
                "books": [{"name": b, "hold_min": self.holds[b], "flag": self.flag_of[b], "family": family_of(b),
                           "cash": start_cash(self.cfg, b), "twin": self.twin[b]}
                          for b in self.books],
                "families": [{"name": n, "about": a} for n, a in FAMILIES],
                "pos_cols": [*POS_COLS, "blocked_since", "swap_ret"], "positions": [row for _, row in self.pos.values()],
                "launch_cols": ["pool", "token", "create_ts", "decided_ts", "liquid", "ret", "status",
                                "pulled_ts", "liq_usd", "flags"],
                "launch": [row for _, row in self.launch.values()], "launch_keep_s": LAUNCH_KEEP_S,
                "canary": bool(self.canary & set(self.books)), "canary_halted": self._canary_halted(),
                "health": self.health}

    def _canary_halted(self) -> bool:
        from tradingbot.engine import CANARY_HALT
        return bool(self._q("SELECT 1 FROM state WHERE key=? LIMIT 1", (CANARY_HALT,)))

    def delta(self, since: int) -> tuple[int, dict | None]:
        with self.lock:
            if self.ver == since:
                return since, None
            out = {"now": time.time(),
                   "positions": [row for v, row in self.pos.values() if v > since],
                   "launch": [row for v, row in self.launch.values() if v > since]}
            if self.health_ver > since:
                out["health"] = self.health
            return self.ver, out


PAGE = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>MZFq Quant Desk</title>
<link rel="preconnect" href="https://fonts.googleapis.com"><link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Archivo:wght@500;600;700;800;900&display=swap" rel="stylesheet">
<link rel="icon" href="data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 100 100'%3E%3Crect width='100' height='100' fill='%230A0A0A'/%3E%3Cpolygon points='24,26 76,26 76,39 38,61 76,61 76,74 24,74 24,61 62,39 24,39' fill='%23C8FF4D'/%3E%3C/svg%3E">
<style>
/* MZF Protocol Design System, direction Signal: ink first, lime as a fill only, 2px rules, square corners. */
:root{--ground-app:#f2f2f0;--surface:#fff;--sunken:#f2f2f0;--band:#0a0a0a;--ink:#0a0a0a;--ink-2:#4a4a4a;--ink-3:#6b6b6b;
--on-band:#fff;--on-band-2:#b5b5b5;--lime:#c8ff4d;--lime-hover:#b5f22e;--lime-tint:#eeffc2;--on-lime:#0a0a0a;--rule:#0a0a0a;
--rule-soft:#d9d9d6;--pos:#157347;--neg:#c62828;--warn:#b45309;--focus:#0a0a0a;
--sans:"Archivo",system-ui,-apple-system,"Segoe UI",sans-serif;--mono:ui-monospace,"SF Mono",Menlo,Consolas,monospace}
@media (prefers-color-scheme:dark){:root{--ground-app:#121212;--surface:#161616;--sunken:#1e1e1e;--band:#f2f2f0;--ink:#fff;
--ink-2:#b5b5b5;--ink-3:#8a8a8a;--on-band:#0a0a0a;--on-band-2:#4a4a4a;--lime-tint:#2a3313;--rule:#fff;--rule-soft:#2e2e2e;
--pos:#5cd68a;--neg:#ff6b6b;--warn:#f5a524;--focus:#c8ff4d}}
*{box-sizing:border-box}
body{margin:0;background:var(--ground-app);color:var(--ink);font:500 16px/1.5 var(--sans)}
.num{font-variant-numeric:tabular-nums}
.label{font-size:12px;line-height:1.2;font-weight:700;letter-spacing:.06em;text-transform:uppercase}
.mono{font:500 13px/1.4 var(--mono)}
header{display:flex;flex-wrap:wrap;gap:16px;align-items:center;justify-content:space-between;padding:20px 32px;
background:var(--surface);border-bottom:2px solid var(--rule)}
.lockup{display:flex;align-items:center;gap:12px}
.lockup svg{width:40px;height:40px;flex:none}.mk-sq{fill:#0a0a0a}.mk-z{fill:#c8ff4d}
@media (prefers-color-scheme:dark){.mk-sq{fill:#c8ff4d}.mk-z{fill:#0a0a0a}}
.word{font-weight:900;font-size:26px;letter-spacing:-.04em;line-height:1}
.desc{font-weight:700;font-size:11px;letter-spacing:.22em;line-height:1;margin-top:4px}
.status{display:flex;flex-wrap:wrap;gap:8px;align-items:center}
.tag{display:inline-flex;align-items:center;gap:6px;padding:4px 8px;border:2px solid var(--rule);background:var(--surface);
color:var(--ink);font-size:12px;font-weight:700;letter-spacing:.06em;text-transform:uppercase;white-space:nowrap}
.tag.lime{background:var(--lime);color:var(--on-lime);border-color:var(--rule)}
.tag.ink{background:var(--ink);color:var(--surface);border-color:var(--ink)}
.tag.neg{color:var(--neg);border-color:var(--neg)}
.dot{width:8px;height:8px;background:currentColor}
main{max-width:1360px;margin:0 auto;padding:32px;display:grid;gap:24px}
main[hidden],[hidden]{display:none!important}
h1{margin:0;font-size:30px;line-height:1.05;font-weight:800;letter-spacing:-.02em}
.lead{margin:6px 0 0;color:var(--ink-2);font-size:14px}
.stats{display:grid;grid-template-columns:repeat(auto-fit,minmax(200px,1fr));gap:16px}
.stat{padding:20px;border:2px solid var(--rule);background:var(--surface);display:flex;flex-direction:column;gap:8px;min-width:0}
.stat .label{color:var(--ink-2)}
.stat .v{font-size:36px;line-height:1;font-weight:800;letter-spacing:-.03em;font-variant-numeric:tabular-nums;overflow-wrap:anywhere}
.stat .h{font-size:12px;line-height:1.4;font-weight:600;color:var(--ink-2)}
.stat.lime{background:var(--lime);color:var(--on-lime)}.stat.lime .label,.stat.lime .h{color:var(--on-lime)}
.cols{display:grid;grid-template-columns:minmax(0,1fr) 360px;gap:24px;align-items:start}
@media (max-width:1100px){.cols{grid-template-columns:minmax(0,1fr)}}
.card{border:2px solid var(--rule);background:var(--surface);padding:28px;min-width:0}
.card h2{margin:0 0 4px;font-size:24px;line-height:1.15;font-weight:800;letter-spacing:-.02em}
.card .sub{margin:0 0 16px;color:var(--ink-2);font-size:14px}
.eyebrow{color:var(--ink-2);margin:0 0 6px}
.scroll{overflow-x:auto}
.gl-h{margin:22px 0 6px;font-size:16px}.gl-sticky td:first-child,.gl-sticky th:first-child{position:sticky;left:0;background:var(--surface);z-index:1}
.gl-fail td{opacity:.45}.gl-fail td.gl-why{opacity:1}.gl-pend{font-style:italic}
.gl-bar{display:inline-block;width:56px;height:6px;background:var(--sunken);border:1px solid var(--rule-soft);vertical-align:middle;margin-right:4px}.gl-bar i{display:block;height:100%;background:var(--pos)}
.gl-sec{display:grid;gap:24px;min-width:0}
.gl-cols{display:grid;grid-template-columns:repeat(auto-fit,minmax(320px,1fr));gap:16px;align-items:start}.gl-open{border:2px solid var(--rule);padding:14px;margin:0 0 14px}.gl-open .big{font-size:28px;font-weight:800;line-height:1.1}
.gl-kv{display:grid;grid-template-columns:repeat(auto-fill,minmax(130px,1fr));gap:8px 14px;margin:10px 0;font-size:13px}.gl-kv b{display:block;font-size:15px}
.gl-cb{margin:0 4px 0 0;padding:3px 8px;border:1px solid var(--rule);background:var(--surface);color:inherit;font:inherit;cursor:pointer}.gl-cb:disabled{opacity:.35;cursor:default}.gl-colp{border:1px solid var(--rule);padding:10px;margin:0 0 10px;max-width:460px}.gl-crow{display:flex;align-items:center;gap:8px;padding:4px 2px;border-bottom:1px solid var(--rule-soft)}.gl-crow label{cursor:pointer}.gl-grip{cursor:grab;color:var(--muted,#888);user-select:none}.gl-lk a{margin-right:6px;font-size:12px}.gl-spark{vertical-align:middle}
.exp{border:0;background:none;cursor:pointer;font:inherit;color:var(--ink);opacity:.5;padding:0 5px 0 0}
.exp:hover{opacity:1}
.pdetail td{padding:4px 10px 10px;border-top:0}
.abort{margin-left:8px;border:2px solid var(--neg);background:none;color:var(--neg);font:inherit;font-weight:800;font-size:11px;padding:2px 8px;cursor:pointer;vertical-align:middle}
.abort:hover{background:var(--neg);color:var(--surface)}
table{border-collapse:collapse;width:100%;font-size:14px;font-variant-numeric:tabular-nums}
th{font-size:12px;font-weight:700;letter-spacing:.06em;text-transform:uppercase;color:var(--ink-2);text-align:right;
padding:8px 9px;border-bottom:2px solid var(--rule);white-space:nowrap;cursor:pointer;user-select:none}
td{padding:10px 9px;text-align:right;border-bottom:1px solid var(--rule-soft);white-space:nowrap}
th:first-child,td:first-child{text-align:left;padding-left:0}th:last-child,td:last-child{padding-right:0}
tr.lead-row td{background:var(--lime-tint)}
.pos{color:var(--pos)}.neg{color:var(--neg)}.muted{color:var(--ink-3)}
.book{font-weight:700}
.two{display:grid;grid-template-columns:repeat(auto-fit,minmax(380px,1fr));gap:24px}
@media (max-width:520px){.two{grid-template-columns:minmax(0,1fr)}main{padding:16px}header{padding:16px}.card{padding:20px}.stat .v{font-size:30px}}
/* live feed: an inverted band */
.feed{background:var(--band);color:var(--on-band);border:2px solid var(--band);padding:28px}
.feed h2{margin:0;font-size:24px;line-height:1.15;font-weight:800;letter-spacing:-.02em}
.feed .sub{margin:4px 0 16px;color:var(--on-band-2);font-size:14px}
.feed ul{list-style:none;margin:0;padding:0;max-height:72vh;overflow-y:auto}
.feed li{display:grid;grid-template-columns:64px 1fr auto;gap:8px;align-items:center;padding:10px 0;
border-bottom:1px solid color-mix(in srgb,var(--on-band) 18%,transparent);font-size:14px}
.feed li.new{animation:flash 2.4s ease-out}
@keyframes flash{from{background:var(--lime);color:var(--on-lime)}to{background:transparent}}
.feed .t{color:var(--on-band-2)}
.feed .bk{display:block;color:var(--on-band-2);font-size:12px;font-weight:600}
.side{font-size:11px;font-weight:800;letter-spacing:.06em;padding:2px 6px;margin-right:6px;border:2px solid var(--on-band)}
.side.buy{background:var(--lime);color:var(--on-lime);border-color:var(--lime)}
.r{font-weight:800;font-variant-numeric:tabular-nums}
.feed .pos{color:#5cd68a}.feed .neg{color:#ff6b6b}
@media (prefers-color-scheme:dark){.feed .pos{color:#157347}.feed .neg{color:#c62828}}
footer{max-width:1360px;margin:0 auto;padding:0 32px 32px;color:var(--ink-3);font-size:12px;font-weight:600}
:focus-visible{outline:2px solid var(--focus);outline-offset:2px}
.win{display:flex;align-items:center;gap:8px;flex-wrap:wrap}.win .label{margin-right:4px}
.win button{min-height:36px;padding:0 12px;border:2px solid var(--rule);background:var(--surface);color:var(--ink);font:700 13px/1 inherit;font-family:inherit;cursor:pointer;border-radius:0}
.win button.on{background:var(--lime);color:var(--on-lime)}.win button:focus-visible{outline:2px solid var(--focus);outline-offset:2px}
.tabs{display:flex;gap:0;flex-wrap:wrap;background:var(--surface);border-bottom:2px solid var(--rule);padding:0 32px}
.tabs a{display:inline-flex;align-items:center;min-height:44px;padding:0 16px;font-size:14px;font-weight:700;color:var(--ink);
text-decoration:none;border-right:2px solid var(--rule)}.tabs a:first-child{border-left:2px solid var(--rule)}
.tabs a.on{background:var(--lime);color:var(--on-lime)}.tabs a:hover:not(.on){background:var(--sunken)}
@media (max-width:520px){.tabs{padding:0 16px}.tabs a{padding:0 10px;font-size:13px}}
a.lk{color:inherit;text-decoration:underline;text-decoration-thickness:1px;text-underline-offset:3px}
a.lk:hover{text-decoration-thickness:2px}
.filters{display:flex;flex-wrap:wrap;gap:8px;margin:0 0 16px;align-items:center}
.filters select,.filters input,.more button{min-height:44px;padding:0 12px;border:2px solid var(--rule);background:var(--surface);
color:var(--ink);font:600 14px/1 var(--sans);border-radius:0}
.filters input{min-width:180px}.more{margin:16px 0 0;display:flex;gap:12px;align-items:center;flex-wrap:wrap}
.more button{cursor:pointer;font-weight:700}.more button:hover{background:var(--sunken)}
.tag.warn{color:var(--warn);border-color:var(--warn)}
.tabs.sub{background:var(--sunken)}.tabs.sub a{min-height:40px;font-size:13px}
.progs{display:grid;grid-template-columns:repeat(auto-fit,minmax(420px,1fr));gap:24px}
@media (max-width:520px){.progs{grid-template-columns:minmax(0,1fr)}}
.prog h2{font-size:30px!important;line-height:1.05!important}.prog h2 a{color:inherit;text-decoration:none}.prog h2 a:hover{text-decoration:underline}
.kv{display:grid;grid-template-columns:repeat(auto-fit,minmax(130px,1fr));gap:12px;margin:12px 0 20px}
.kv div{border:2px solid var(--rule);padding:12px;display:flex;flex-direction:column;gap:4px;min-width:0}
.kv b{font-size:22px;font-weight:800;letter-spacing:-.02em;font-variant-numeric:tabular-nums;overflow-wrap:anywhere}
.kv span{font-size:11px;font-weight:700;letter-spacing:.06em;text-transform:uppercase;color:var(--ink-2)}
.note{margin:0 0 16px;padding:12px 16px;border:2px solid var(--warn);color:var(--warn);font-size:14px;font-weight:600}
th.l,td.l{text-align:left}.stat .v.nm{font-size:26px;letter-spacing:-.02em}.tag.sm{font-size:11px;padding:2px 6px}
.fams{display:grid;grid-template-columns:repeat(auto-fit,minmax(320px,1fr));gap:24px}
.fams .card h2 a{color:inherit;text-decoration:none}.fams .card h2 a:hover{text-decoration:underline}
.mini td,.mini th{padding:7px 6px}
.chart svg{width:100%;height:260px;display:block}
.chart .ax{font:600 11px var(--sans);fill:var(--ink-2)}
.legend{display:flex;flex-wrap:wrap;gap:6px 16px;margin:10px 0 0;font-size:13px;font-weight:600}
.legend span{display:inline-flex;align-items:center;gap:6px}.legend svg{width:28px;height:8px}
</style></head><body>
<header>
<div class="lockup"><svg viewBox="0 0 100 100" aria-hidden="true"><rect class="mk-sq" width="100" height="100"/><polygon class="mk-z" points="24,26 76,26 76,39 38,61 76,61 76,74 24,74 24,61 62,39 24,39"/></svg>
<div><div class="word">MZFq</div><div class="desc">QUANT DESK</div></div></div>
<div class="status"><span id="conn" class="tag"><span class="dot"></span>Connecting</span><span id="health" class="tag">Bot</span>
<span id="built" class="label muted"></span>
<button id="signout" onclick="signOut()" title="Sign out of this device" style="padding:4px 10px;border:2px solid var(--rule);background:var(--surface);color:var(--ink);cursor:pointer;font:inherit;font-weight:700;font-size:12px">Sign out</button></div>
</header>
<nav class="tabs" aria-label="Programs"><a href="#/" data-v="programs">MZFq</a><a href="#/supermeme" data-v="supermeme" id="tab-meme">Supermeme</a><a href="#/shorts" data-v="shorts">MZF Short Only</a><a href="#/drift" data-v="drift">Funding drift</a><a href="#/ipo" data-v="ipo">IPO shorts</a><a href="#/dipbook" data-v="boxdip">Dip book</a><a href="#/grad" data-v="boxgrad">Grad sniper</a></nav>
<nav class="tabs sub" id="subtabs" aria-label="Supermeme"><a href="#/supermeme" data-v="overview">Overview</a><a href="#/ledger" data-v="ledger">Trade ledger</a><a href="#/books" data-v="books">Books &amp; families</a><a href="#/market" data-v="market">Market</a><a href="#/wallets" data-v="wallets">Wallets</a><a href="#/pools" data-v="pools">Pool tracker</a><a href="#/settings" data-v="settings">Canary</a></nav>
<main id="v-programs" hidden>
<div><p class="label eyebrow">Quant programs · paper trading</p><h1>MZFq</h1>
<p class="lead">Each program holds its strategies; Supermeme's are grouped into families of books. Everything here is paper trading.</p></div>
<div class="stats" id="p-stats"></div>
<div class="progs" id="progs"></div>
</main>
<main id="v-shorts" hidden>
<div><p class="label eyebrow"><a class="lk" href="#/">MZFq</a> · program</p><h1>MZF Short Only</h1>
<p class="lead" id="sh-about">Short-only strategies on centralised-exchange perps.</p></div>
<div id="sh-books" class="win"></div>
<div id="sh-note"></div>
<div class="stats" id="sh-stats"></div>
<section class="card"><p class="label eyebrow">Strategy</p><h2 id="sh-strat">Strategy 1: listing shorts</h2><p class="sub">Per group, against the research expectation per trade (after costs and funding). Judge after 30+ closed trades.</p><div class="scroll"><table id="sh-groups"></table></div></section>
<section class="card"><p class="label eyebrow">Leverage</p><h2>Return profiles at 1x, 2x, 3x, 4x</h2><p class="sub" id="sh-lsub">The book's own shorts scaled by L (a short already at 2% of open interest can't grow), isolated margin, liquidated when the highest price seen goes 1/L − 2.5% above entry; profits not reinvested. Backtest column: half the historical edge, $1M.</p>
<div class="scroll"><table id="sh-lev"></table></div><div id="sh-levchart"></div></section>
<section class="card"><p class="label eyebrow">Market</p><h2>Picks against the market</h2><p class="sub" id="sh-msub">Every listing that traded, on one yardstick: spot price 5 minutes after the first trade to each horizon, 0.2% round trip, no funding, a short floored at -100%. Picks = the listings the book shorted.</p>
<div class="filters"><select id="sh-mh" aria-label="Horizon"></select></div><div class="scroll"><table id="sh-market"></table></div><p class="sub" id="sh-mgap"></p></section>
<section class="card chart"><p class="label eyebrow">Equity</p><h2>Net asset value</h2><p class="sub">Hourly NAV (cash + open shorts marked to market, funding and fees included). Dashed: the starting capital.</p><div id="sh-chart"></div></section>
<section class="card"><p class="label eyebrow">Positions</p><h2>Open shorts</h2><div class="scroll"><table id="sh-open"></table></div></section>
<section class="card"><p class="label eyebrow">Positions</p><h2>Closed shorts</h2><div class="scroll"><table id="sh-closed"></table></div></section>
<section class="card"><p class="label eyebrow">Detector</p><h2>Recent listings</h2><p class="sub" id="sh-lcount"></p><div class="scroll"><table id="sh-listings"></table></div></section>
</main>
<main id="v-drift" hidden>
<div><p class="label eyebrow"><a class="lk" href="#/">MZFq</a> · program · paper</p><h1>Funding drift</h1>
<p class="lead" id="dr-about">Trades around funding settlements on extreme-funding perps. Paper books on real order books (VWAP fills, venue fees); funding is booked at the predicted rate at the flip, then corrected to the rate the venue actually paid (~3 min after the settlement). No money at risk.</p></div>
<div id="dr-books" class="win"></div>
<div id="dr-note"></div>
<div class="stats" id="dr-stats"></div>
<section class="card"><p class="label eyebrow">Books</p><h2>All drift books</h2><div class="scroll"><table id="dr-all"></table></div></section>
<section class="card"><p class="label eyebrow">Venues</p><h2 id="dr-vh">By venue</h2><p class="sub" id="dr-cfg"></p><div class="scroll"><table id="dr-venues"></table></div></section>
<section class="card chart"><p class="label eyebrow">Equity</p><h2>Paper equity</h2><p class="sub">Book equity after each closed trade (all venues). Dashed: the starting paper equity.</p><div id="dr-chart"></div></section>
<section class="card"><p class="label eyebrow">Watching</p><h2>Next settlements</h2><p class="sub" id="dr-wsub">Settlements the book is tracking, soonest first: it enters at the time shown if |funding| still clears the bar and the book has depth and margin.</p><div class="scroll"><table id="dr-watch"></table></div></section>
<section class="card"><p class="label eyebrow">Positions</p><h2>Open trades</h2><div class="scroll"><table id="dr-open"></table></div></section>
<section class="card"><p class="label eyebrow">Positions</p><h2>Closed trades</h2><p class="sub">Newest first, last 100.</p><div class="scroll"><table id="dr-closed"></table></div></section>
<section class="card"><p class="label eyebrow">Skips</p><h2>Settlements not traded</h2><div class="scroll"><table id="dr-skips"></table></div></section>
</main>
<main id="v-ipo" hidden>
<div><p class="label eyebrow"><a class="lk" href="#/">MZFq</a> · program · paper · equity borrow</p><h1>IPO shorts</h1>
<p class="lead" id="ipo-about">US IPOs raising $500M or more: short at the day-63 close, cover at the day-126 close, no stop, each short paired with a long QQQ leg of the same dollars. Paper only, synced once a day after the US close (10:15 Melbourne). Borrow = IBKR's public shortable file (fee %/yr and shares available), read at every sync.</p></div>
<div id="ipo-note"></div>
<div class="stats" id="ipo-stats"></div>
<section class="card"><p class="label eyebrow">Positions</p><h2>Open shorts</h2><p class="sub">Net = short return after 0.3% cost and borrow: b5 = 5%/yr flat, real = IBKR's logged fee each day. Hedged = net + the QQQ leg (0.02% cost).</p><div class="scroll"><table id="ipo-open"></table></div></section>
<section class="card"><p class="label eyebrow">Pipeline</p><h2>Upcoming entries</h2><p class="sub">Dates estimated from the NYSE calendar; the entry is that day's US close. Borrow is the latest IBKR read.</p><div class="scroll"><table id="ipo-up"></table></div></section>
<section class="card"><p class="label eyebrow">Positions</p><h2>Closed shorts</h2><p class="sub" id="ipo-csub"></p><div class="scroll"><table id="ipo-closed"></table></div></section>
<section class="card"><p class="label eyebrow">Sync</p><h2>Sync log</h2><div class="scroll"><table id="ipo-log"></table></div></section>
</main>
<main id="v-boxgrad" hidden>
<div><p class="label eyebrow"><a class="lk" href="#/">MZFq</a> · program · Hetzner box graduation ride sniper · real money only when armed</p><h1>Grad sniper</h1>
<p class="lead">Trades from the box's graduation sniper (grad_arm.py ride mode), shipped here by <span class="mono">gradship.py</span> every few seconds. Ride = our buy completes a pump.fun curve, then we sell when a bot migrates it (or migrate it ourselves). Net = the sniper wallet's real SOL change over the trade. Times are UTC.</p></div>
<div id="bg-note"></div>
<section class="card" id="bg-opennow"><p class="label eyebrow">Open now · ride and bundle tester</p><h2>Open trades</h2><p class="sub" id="bg-osub">Both books share the sniper wallet; each column shows that book's open bags (live from gradlive.py every second).</p>
<div id="bg-open" class="gl-cols"></div><div id="bg-closes"></div><p class="sub" id="bg-closemsg"></p></section>
<div id="bg-subs" class="win"></div>
<div class="gl-sec" id="bg-ride-sec">
<section class="card" id="bg-live"><p class="label eyebrow">Live · every second from the box</p><h2>Curves and completions</h2><p class="sub" id="bg-lsub">Waiting for the box's gradlive.py.</p>
<h3 class="gl-h" style="display:flex;align-items:center;gap:10px">Curves the sniper is watching <button class="gl-cb" style="font-size:13px;font-weight:600" onclick="glColToggle()">Columns</button></h3><div id="bg-colpanel" class="gl-colp" hidden></div><p class="sub">Sorted by SOL left to complete (constant product + 1.25% fee est). Txns and volume come from reserve changes between 1 s reads, so trades inside the same second count as one. Holders / top 1 / top 10 / dev = % of supply without the curve's own account (top holders every 30 s, holder count every 2 min). Sniper = what grad_arm did with the curve in the last 24 h.</p><div class="scroll gl-sticky"><table id="bg-curves"></table></div>
<h3 class="gl-h">Recent completions</h3><p class="sub">Watched curves seen completing, then the pump AMM pool appearing (= migrated; lag measured by 1 s reads). Newest first.</p><div class="scroll"><table id="bg-comps"></table></div></section>
<div class="stats" id="bg-stats"></div>
<section class="card"><p class="label eyebrow">Ride</p><h2>Ride trades</h2><p class="sub" id="bg-tsub">Ride trades only (bundle trader trades are in the Bundle trader section). Newest first. Cost = SOL our curve buy really took (the stop loss base; the max allowed incl. slippage shows on hover); Net % is of that. Mig = seconds from our buy landing to the bot's migration; After mig = slots from the migration to our sell landing (slots ran ~0.22 s on 12-18, so a 60 s hold reads ~275). Hold-after = what the bag would have been worth that long after our sell vs what we sold it for (estimate, others' trades taken as they were).</p><div class="scroll"><table id="bg-trades"></table></div></section>
<section class="card"><p class="label eyebrow">Migration to our sell</p><h2>P&amp;L if we had sold earlier</h2><p class="sub">Per trade: net SOL (and % of SOL put in) had we sold the whole bag at each mark after the bot's migration, priced into the pool's reserves then (boost included, pool fee at our real sell's rate, buy cost and tips as they were). Last column = our real sell. Summary = every trade sold at that mark. From box gradmarks.py.</p><div class="scroll"><table id="bg-msum"></table></div><div class="scroll"><table id="bg-marks"></table></div></section>
<section class="card"><p class="label eyebrow">Hold length</p><h2>Return if held N s from the migration</h2><p class="sub">Each row = the TOTAL hold, counted from the winning migration (the live hold clock starts when we see it, ~0.4-1 s later). Built per trade from the marks before our sell, our real sell, and the hold-after reads after it (between hold-after reads the value is interpolated, column Interp). Rows cover different trades: compare holds on the "same trades" table below. % = of the real buy cost. "With SL 30" = stopped at the first known point from +2 s at -30% or worse (rough: points are 5-60 s apart, so trips between them are missed). Net as sold = what those same trades really made.</p><div class="scroll"><table id="bg-htot"></table></div><p class="sub" id="bg-htot-c-h"></p><div class="scroll"><table id="bg-htot-c"></table></div></section>
<section class="card"><p class="label eyebrow">Hold-after</p><h2>Move after our sell</h2><p class="sub">Per delay after OUR SELL (not a total hold: our sells came at different times): mean / median move of the bag's value vs our sell, share of trades up, and summed net if held vs net as sold (trades with a hold-after row only).</p><div class="scroll"><table id="bg-hold"></table></div></section>
<section class="card"><p class="label eyebrow">Days</p><h2>By UTC day</h2><div class="scroll"><table id="bg-days"></table></div></section>
<section class="card"><p class="label eyebrow">Completed curves</p><h2>Why we didn't buy each completed curve</h2><p class="sub" id="bg-msub">Every standard graduation (verified by the shred feed's migration check, seed 50-100 SOL) plus every completion gradlive.py saw on a watched curve, one reason per coin: what the sniper did, its last ride skip at or before the completion, or, with no sniper decision, whether the curve completed outside our window.</p><div class="scroll"><table id="bg-miss"></table></div><p class="label eyebrow" style="margin-top:10px">Each coin, newest first</p><div class="scroll"><table id="bg-missrows"></table></div></section>
<section class="card"><p class="label eyebrow">Triggers</p><h2>Why trades were skipped (24 h)</h2><p class="sub" id="bg-ssub"></p><div class="scroll"><table id="bg-skips"></table></div></section>
<section class="card"><p class="label eyebrow">Triggers</p><h2>RTS and top holder skips (24 h)</h2><p class="sub">Every ride trigger the sniper skipped on its rts / top 10 / top 1 gate, newest first, with the coin's value and the limit at the time. 'not known yet' = history or balances still loading (the sniper retries on the next push).</p><div class="scroll"><table id="bg-gates"></table></div></section>
<section class="card"><p class="label eyebrow">Triggers</p><h2>Recent triggers</h2><p class="sub">Newest first, last 150 rows the sniper logged other than trades.</p><div class="scroll"><table id="bg-events"></table></div></section>
<section class="card"><p class="label eyebrow">Log</p><h2>Sniper log (tail)</h2><pre id="bg-log" style="white-space:pre-wrap;word-break:break-word;background:var(--sunken);border:2px solid var(--rule-soft);padding:10px;max-height:420px;overflow:auto;font:500 12px/1.5 var(--mono);margin:0"></pre></section>
</div>
<div class="gl-sec" id="bg-crew-sec" hidden>
<section class="card" id="bg-crew"><p class="label eyebrow">Bundle trader · own lock, same wallet</p><h2>Bundle trader: live</h2><p class="sub" id="bg-csub">The tester inside grad_arm (GRAD_CREW). On a migration where the curve was completed in the migration slot (bundled), it gates on rts and top 10 from the ride tracker, reads the pool once, skips if big money is already in or the read is too late, then buys on the pool and holds a plain fixed time. Its trades are kept out of the ride numbers (Ride sniper section). Net = the tester ledger (our lamport change in each of its own landed txs).</p><div class="stats" id="bg-cstats"></div><h3 class="gl-h">Open tester trades</h3><div id="bg-copen"></div><h3 class="gl-h">Closed tester trades (live)</h3><div class="scroll"><table id="bg-ctrades"></table></div></section>
<section class="card"><p class="label eyebrow">Bundle trader · paper</p><h2>Paper trades</h2><div class="stats" id="bg-cpstats"></div><p class="sub" id="bg-cpsub"></p><div class="scroll"><table id="bg-cpaper"></table></div></section>
<section class="card"><p class="label eyebrow">Bundle trader · attempts per coin</p><h2 style="display:flex;align-items:center;gap:10px">Every attempt per coin <label style="font-size:13px;font-weight:500"><input type="checkbox" id="bg-cmulti" onchange="renderGradCrew()"> only coins with 2+ attempts</label></h2><p class="sub">Newest coin first. Each line is one thing the trader did on that coin, oldest first: waited for the completing buy, skipped (why, with rts / top10 at that moment), bought (bag and net, or no bag and why, and whether it re-armed), or saw a later migration it ignored. Slots = since the line before. Times UTC.</p><div id="bg-ccoins"></div></section>
<section class="card"><p class="label eyebrow">Bundle trader · decisions</p><h2 style="display:flex;align-items:center;gap:10px">Decisions <label style="font-size:13px;font-weight:500"><input type="checkbox" id="bg-cnb" onchange="renderGradCrew()"> show not-bundled migrations</label></h2><p class="sub">Newest first: every bundled migration the tester looked at, what it decided and why. BUY rows are the trades above.</p><div class="scroll"><table id="bg-cdec"></table></div><h3 class="gl-h">Skip reasons (24 h)</h3><div class="scroll"><table id="bg-cskips"></table></div></section>
</div>
</main>
<main id="v-boxdip" hidden>
<div><p class="label eyebrow"><a class="lk" href="#/">MZFq</a> · program · Hetzner box dip runner · real money only when armed</p><h1>Dip book</h1>
<p class="lead">Fires and trades from the box's dip runner, shipped to this page by <span class="mono">dipship.py</span> every few seconds. Fire = a single-slot drop of 20%+ in a hand-made pumpswap pool; mid net = the pool mid-to-mid over the hold after a 1% cost (-100% on a pull); trades = real fills (wallet change). Times are UTC; fire times are estimated from the slot (≈).</p></div>
<div id="bd-note"></div>
<div class="stats" id="bd-stats"></div>
<section class="card"><p class="label eyebrow">Fires</p><h2>Mid-to-mid by group</h2><div class="scroll"><table id="bd-groups"></table></div></section>
<section class="card"><p class="label eyebrow">Capital</p><h2>Capital account</h2><p class="sub">Money moved into or out of the dip wallet (box ledger dip-capital.jsonl). Book P&amp;L above = wallet balance minus net capital in.</p><div class="scroll"><table id="bd-cap"></table></div></section>
<section class="card"><p class="label eyebrow">Trades</p><h2>Per-run stats</h2><p class="sub" id="bd-rsub">One row per runner start (the runner's trade number restarts at 1). Net = the executor's true net per trade; SOL = wallet change summed over the run's trades. Trapped = the trade lost 90%+, or it lost 25%+ and the pool was pulled before our sell landed (pull slot from the trigger's mid row for the fire vs our sell slot = fire N + land + hold); trap % is of trades with a known answer. Dodged = the trigger saw the pool pulled in its measure window, but after our sell landed (we got out first). Mean ex-traps = mean net of every trade that was not trapped, dodged ones included. Land = slot of our buy after the fire slot N (1 = N+1); send→land = slots from send to landing. Hold = slots from our buy to our sell.</p><div class="scroll"><table id="bd-runs"></table></div></section>
<section class="card"><p class="label eyebrow">Trades</p><h2>Real trades</h2><p class="sub" id="bd-tsub"></p><div class="scroll"><table id="bd-trades"></table></div></section>
<section class="card"><p class="label eyebrow">Fires</p><h2>Recent fires</h2><p class="sub">Newest first, last 300. Busy = act10 ≥ 6 with a full 10-slot window and the runner's trade filter passed (the fires an armed run trades).</p><div class="scroll"><table id="bd-fires"></table></div></section>
<section class="card"><p class="label eyebrow">Log</p><h2>Runner log (tail)</h2><pre id="bd-log" style="white-space:pre-wrap;word-break:break-word;background:var(--sunken);border:2px solid var(--rule-soft);padding:10px;max-height:420px;overflow:auto;font:500 12px/1.5 var(--mono);margin:0"></pre></section>
</main>
<main id="v-overview">
<div><p class="label eyebrow"><a class="lk" href="#/">MZFq</a> · Supermeme · paper books on Solana launches, simulated fills on live Jupiter quotes</p><h1>Supermeme</h1>
<p class="lead">Every book starts at $10,000. Trades and every table update live, within two seconds of a trade.</p></div>
<div class="stats">
<div class="stat lime"><span class="label">Leading book</span><span class="v nm" id="s-lead">-</span><span class="h" id="s-lead-h"></span></div>
<div class="stat"><span class="label">P&amp;L, all books</span><span class="v num" id="s-pnl">-</span><span class="h" id="s-pnl-h"></span></div>
<div class="stat"><span class="label">Closed trades</span><span class="v num" id="s-trades">-</span><span class="h" id="s-trades-h"></span></div>
<div class="stat"><span class="label">Trades, last hour</span><span class="v num" id="s-rate">0</span><span class="h">Closed in the past 60 minutes</span></div>
</div>
<section class="card" id="feint-card" hidden><p class="label eyebrow">Launch canary · real money</p><h2>Feint probes <span id="feint-switch"></span></h2>
<p class="sub">Every liquid pool gets a $25 buy-and-sell-back probe that keeps nothing. <b>alive</b> = liquidity held, <b>pulled</b> = the operator withdrew in reaction, <b>inconclusive</b> = the probe could not be placed (the note says why; "wallet SOL low" means a wallet needs topping up). Stop the run if pulled climbs, wallets run low, or feints stall.</p>
<div class="stats" id="feint-tiles"></div>
<div class="two"><div class="scroll"><table id="feint-notes"></table></div><div class="scroll"><table id="feint-feed"></table></div></div></section>
<div class="cols">
<section class="card"><p class="label eyebrow">Books</p><h2>Results by book</h2>
<p class="sub">Sorted by return. Click a header to sort. Open trades count at cost until sold; a trade with no route out counts as $0 until a later sale gets through. Rugged = closed at −80% or worse.</p>
<div class="scroll"><table id="books"></table></div></section>
<aside class="feed"><p class="label" style="color:var(--on-band-2);margin:0 0 6px">Live</p><h2>Trades</h2>
<p class="sub" id="feed-sub">Newest first</p><ul id="feed"></ul></aside>
</div>
<div class="win" id="win"><span class="label">Launch window</span><button data-w="3600">1 h</button><button data-w="21600" class="on">6 h</button><button data-w="86400">24 h</button></div>
<div class="two">
<section class="card"><p class="label eyebrow">Launch scorer · last <span id="lh">6</span> h</p><h2>Ideal trades</h2>
<p class="sub">Pool price at second ~6.5 in, minute 6 out, 6% cost. The yardstick the books are measured against.</p>
<div class="scroll"><table id="outcomes"></table></div></section>
<section class="card"><p class="label eyebrow">Execution · last <span id="lh2">6</span> h</p><h2>Real against ideal</h2>
<p class="sub">Each book's fills against the ideal trade on the same pools, and the signals it did not fill.</p>
<div class="scroll"><table id="gaps"></table></div></section>
</div>
</main>
<main id="v-market" hidden>
<div><p class="label eyebrow"><a class="lk" href="#/supermeme">Supermeme</a> · meme market monitor · hand-made pumpswap pools</p><h1>Market</h1>
<p class="lead">How the launch market is behaving, hour by hour, against the past week: who is launching, how fast they pull, how much buying arrives, and whether our edge is holding. Ideal = the scorer's prices (second ~6.5 in, minute 6 out, 6% cost).</p></div>
<div id="mk-note"></div>
<div class="stats" id="mk-stats"></div>
<section class="card"><p class="label eyebrow">Shifts</p><h2>Moved away from the past week</h2><p class="sub" id="mk-shift-sub"></p><div class="scroll"><table id="mk-shifts"></table></div></section>
<section class="card"><p class="label eyebrow">Flags</p><h2>Saved flags</h2><p class="sub" id="mk-flag-sub"></p><div class="scroll"><table id="mk-flags"></table></div>
<h2 style="margin-top:24px">What the flags meant for sz</h2><p class="sub">Since sz's first trade: sz (size-weighted) and the market (ideal mean) in each measure's flagged hours against every other hour. A big negative gap means that kind of shift hurts sz.</p><div class="scroll"><table id="mk-flagsum"></table></div></section>
<section class="card"><p class="label eyebrow">Flag tracker</p><h2>Can a flag drive a switch?</h2><p class="sub" id="mk-trk-sub"></p><div class="scroll"><table id="mk-trk-pass"></table></div><div class="scroll"><table id="mk-trk-books"></table></div><h2 style="margin-top:24px" id="mk-trk-h"></h2><div class="scroll"><table id="mk-trk"></table></div></section>
<div class="two" id="mk-charts"></div>
<section class="card"><p class="label eyebrow">Every measure</p><h2>Last hours against the past week</h2><p class="sub" id="mk-cmp-sub"></p><div class="scroll"><table id="mk-cmp"></table></div></section>
<section class="card"><p class="label eyebrow">Pool size</p><h2>Rug-vs-win by pool size</h2><p class="sub">Liquidity at second 4. Every pool = no filter: the scorer's ideal trade (second ~6.5 in, minute 6 out, 6% cost) on every liquid pool in the band, the yardstick. Rug-vs-win kept = the half the filter keeps (ranked across every band), same measures; vs every pool = kept mean minus every-pool mean. $ at $100 = running total if each pool had been bought at $100. sz = launchrw50_sz's real trades, size-weighted. Bands under $5k are measured only (no book trades them: below the $5k liquidity minimum, and the filter doesn't score them). The last two rows add up the traded bands ($5k+) and the measured-only bands.</p>
<div class="filters"><select id="mk-bwin" aria-label="Window"></select></div><div class="scroll"><table id="mk-bands"></table></div></section>
<section class="card"><p class="label eyebrow">Hourly</p><h2>Hour by hour</h2><p class="sub">Newest first, UTC. Liquid pools by liquidity at second 4 in sz's bands; sz = launchrw50_sz's real trades, size-weighted.</p><div id="mk-imp"></div><div class="scroll"><table id="mk-hours"></table></div></section>
</main>
<main id="v-wallets" hidden>
<div><p class="label eyebrow"><a class="lk" href="#/supermeme">Supermeme</a> · launch canary · real money</p><h1>Wallets</h1>
<p class="lead">The live trading wallets, treasury and reserve with on-chain SOL balances and transaction counts (public RPC, refreshed each minute), and an archive of every wallet and treasury ever used. Addresses only — keys never reach the page.</p></div>
<div id="w-note"></div>
<div class="stats" id="w-tiles"></div>
<section class="card"><p class="label eyebrow">Live set</p><h2>Trading wallets, treasury, reserve</h2><p class="sub">Numbered 1..n in rotation order. SOL = current balance; Txs = signatures on the wallet (feints and trades both count; a fresh wallet funds at one tx, a direct-route rug drains it to ~0).</p><div class="scroll"><table id="w-live"></table></div></section>
<section class="card"><p class="label eyebrow">Top up · real money</p><h2>Top up trading wallets</h2>
<p class="sub">Fund the selected trading wallets up to a target SOL level from the <b>treasury</b> (pulling from the <b>reserve</b> if the treasury is short). Additive and safe while the canary trades — no halt, no restart. A wallet already at the target is skipped. Keys never appear here — only addresses and amounts.</p>
<div style="display:flex;gap:16px;align-items:flex-end;flex-wrap:wrap;margin:4px 0 8px">
<label style="display:flex;flex-direction:column;gap:4px;font-weight:700">Target SOL each<input id="tu-level" type="number" min="0.01" max="5" step="0.01" value="0.08" style="width:120px;padding:6px 8px;border:2px solid var(--rule);background:var(--surface);color:var(--ink);font:inherit"></label>
<button id="tu-go" onclick="canaryTopUp()" style="padding:8px 18px;border:2px solid #000;background:#c9f24d;color:#000;cursor:pointer;font:inherit;font-weight:800">Top up</button></div>
<div style="font-weight:700;font-size:13px;margin:0 0 4px">Which wallets</div>
<div id="tu-wallets" style="display:flex;gap:12px;flex-wrap:wrap;margin:0 0 8px"></div>
<pre id="tu-log" hidden style="white-space:pre-wrap;word-break:break-word;background:var(--sunken);border:2px solid var(--rule-soft);padding:10px;max-height:320px;overflow:auto;font:500 12px/1.5 var(--mono)"></pre></section>
<section class="card"><p class="label eyebrow">Sweep · real money</p><h2>Sweep all dust</h2>
<p class="sub">Sell the leftover dust tokens back into their pools and close the emptied token accounts across every trading wallet now, returning the ~0.002 SOL rent each — the same sweep the bot runs hourly, on demand so a trade's net balance settles right away instead of waiting up to an hour. Open positions are never touched. Safe mid-trade; the canary keeps running.</p>
<button id="sw-go" onclick="canarySweep()" style="padding:8px 18px;border:2px solid #000;background:#c9f24d;color:#000;cursor:pointer;font:inherit;font-weight:800">Sweep all dust</button>
<pre id="sw-log" hidden style="white-space:pre-wrap;word-break:break-word;background:var(--sunken);border:2px solid var(--rule-soft);padding:10px;max-height:320px;overflow:auto;font:500 12px/1.5 var(--mono);margin-top:10px"></pre></section>
<section class="card"><p class="label eyebrow">Rotate · real money</p><h2>Rotate trading wallets</h2>
<p class="sub">Mint a fresh set of wallets and a new treasury, sweep every current wallet and the treasury into it, and fund each new wallet (topping up from the reserve). This <b>halts the canary</b>; restart the bot (fly deploy) to trade the new set, then press Start on the overview. Keys never appear here — only addresses and the plan.</p>
<div style="display:flex;gap:16px;align-items:flex-end;flex-wrap:wrap;margin:4px 0 10px">
<label style="display:flex;flex-direction:column;gap:4px;font-weight:700">Wallets<input id="rot-n" type="number" min="1" max="10" value="10" style="width:90px;padding:6px 8px;border:2px solid var(--rule);background:var(--surface);color:var(--ink);font:inherit"></label>
<label style="display:flex;flex-direction:column;gap:4px;font-weight:700">SOL each<input id="rot-sol" type="number" min="0.01" max="5" step="0.01" value="0.2" style="width:110px;padding:6px 8px;border:2px solid var(--rule);background:var(--surface);color:var(--ink);font:inherit"></label>
<button id="rot-go" onclick="canaryRotate()" style="padding:8px 18px;border:2px solid #000;background:#c9f24d;color:#000;cursor:pointer;font:inherit;font-weight:800">Rotate wallets</button></div>
<pre id="rot-log" hidden style="white-space:pre-wrap;word-break:break-word;background:var(--sunken);border:2px solid var(--rule-soft);padding:10px;max-height:320px;overflow:auto;font:500 12px/1.5 var(--mono)"></pre></section>
<section class="card"><p class="label eyebrow">Archive</p><h2>Retired wallets and treasuries</h2><p class="sub">Every other address the key-free address book has recorded, with its label. Old trading wallets and treasuries should read ~0 SOL once swept.</p><div class="scroll"><table id="w-arch"></table></div></section>
</main>
<main id="v-pools" hidden>
<div><p class="label eyebrow"><a class="lk" href="#/supermeme">Supermeme</a> · launch canary · real money</p><h1>Pool tracker</h1>
<p class="lead">Every pool the canary has probed (feint or 1-slot), with its live state and the ~48s survival verdict. Liquidity, age and the LP-pull time come from the second-4 scorer; live liquidity and the best entry come from a public-RPC read of the pool's reserves (no Helius credits), refreshed every 20 seconds while a pool is under 25 minutes old.</p></div>
<div style="margin:2px 0 14px;display:flex;gap:12px;flex-wrap:wrap;align-items:center"><a href="#/settings" style="display:inline-block;padding:9px 20px;border:2px solid var(--rule);background:var(--surface);color:var(--ink);text-decoration:none;font:inherit;font-weight:700">Probe measurement →</a><button id="pb-abort-all" onclick="abortAll()" style="padding:9px 20px;border:2px solid var(--neg);background:var(--neg);color:var(--surface);cursor:pointer;font:inherit;font-weight:800">ABORT EVERYTHING</button><span class="sub">Sell every open position &amp; cancel every pending probe/entry, kill switch on.</span></div>
<div id="p-note"></div>
<div class="stats" id="p-tiles"></div>
<section class="card" id="p-hold-card" style="display:none"><p class="label eyebrow">Survivor hold curve</p><h2>Does holding a survivor past minute 6 pay?</h2><p class="sub">Enter a survivor at the ~48s confirmation, then sell at each horizon (last live price at or before it, −100% if it rugged first). <b>big</b> = share that hit +100% or more. If the mean and the big-win share keep rising out to 30–60 min, a long hold beats the minute-6 exit.</p>
<div class="scroll"><table id="p-hold"></table></div></section>
<section class="card"><p class="label eyebrow">Feinted pools</p><h2>Live pool state</h2><p class="sub">Newest pool first. <b>Probe@</b> = pool age when we feinted. <b>Liq</b> = liquidity at second 4; <b>Live</b> = latest reserve read; <b>Peak</b> = most liquidity seen after the probe. <b>Pulled@</b> = pool age when the LP was pulled, <b>+probe</b> = how long after our feint. Click <b>▸</b> on a row for the ideal/hindsight numbers (<b>$25 @ m6</b> = a $25 confirmation entry held to minute 6 net of 6% cost, −100% if it later rugged; <b>Enter @conf</b> = that trade as a percent; <b>Best entry</b> = the hindsight-cheapest price before minute 6). These are untouched-pool ideals that overstate the live edge, so they live off the main table.</p>
<div class="filters"><select id="p-filter" aria-label="Filter"><option value="all">All pools</option><option value="entered">Entered (real)</option><option value="survivor">Survivor</option><option value="rugger">Rugger</option><option value="alive">Alive at feint</option><option value="pulled">Pulled</option><option value="live">Still live (&lt;25m)</option><option value="win">Real win</option></select></div>
<div class="scroll"><table id="p-tbl"></table></div></section>
</main>
<main id="v-settings" hidden>
<div><p class="label eyebrow"><a class="lk" href="#/supermeme">Supermeme</a> · launch canary · real money</p><h1>Canary settings</h1>
<p class="lead">Preset modes set every setting at once; edit any field below. <b>Probe, sizing and limit</b> changes take effect immediately (the engine shares this config). <b>Route, budget and fees</b> apply after a restart (fly deploy). Every change is confirmed and saved so it survives a redeploy.</p></div>
<div id="cs-note"></div>
<section class="card" id="fo-card"><p class="label eyebrow">sz fan-out · real money</p><h2>sz rule, $1 from 10 fresh wallets</h2>
<p class="sub">Run the 10-wallet canary from here. Steps: <b>1</b> apply the preset, <b>2</b> restart so the engine picks up the fresh-wallet fan-out, <b>3</b> check every line below is green, <b>4</b> Start. Each trade gets a brand-new treasury and 10 brand-new wallets funded from the canary wallet; after the minute-6 sell the used wallets and old treasury are swept into the next new treasury. <b>Stop</b> halts new buys (an open trade still sells at minute 6). <b>Recover</b> (only while stopped, nothing open) sweeps the batch back to the canary wallet. Addresses and balances only; keys never reach this page.</p>
<div class="stats" id="fo-tiles"></div>
<div id="fo-checks" style="margin:8px 0"></div>
<div style="display:flex;gap:10px;flex-wrap:wrap;align-items:center;margin:8px 0">
<button id="fo-preset" onclick="foPreset()" style="padding:8px 16px;border:2px solid var(--rule);background:var(--surface);color:var(--ink);cursor:pointer;font:inherit;font-weight:700">1 · Apply preset</button>
<button id="fo-restart" onclick="foRestart()" style="padding:8px 16px;border:2px solid var(--rule);background:var(--surface);color:var(--ink);cursor:pointer;font:inherit;font-weight:700">2 · Restart bot</button>
<button id="fo-start" onclick="foStart()" style="padding:8px 18px;border:2px solid #000;background:#c9f24d;color:#000;cursor:pointer;font:inherit;font-weight:800">4 · Start (arm)</button>
<button id="fo-stop" onclick="foStop()" style="padding:8px 18px;border:2px solid var(--neg);background:var(--surface);color:var(--neg);cursor:pointer;font:inherit;font-weight:800">Stop</button>
<button id="fo-recover" onclick="foRecover()" style="padding:8px 16px;border:2px solid var(--rule);background:var(--surface);color:var(--ink);cursor:pointer;font:inherit;font-weight:700">Recover SOL to canary wallet</button>
<span class="sub" id="fo-note"></span></div>
<div class="scroll"><table id="fo-wallets"></table></div>
<p class="label eyebrow" style="margin-top:12px">Canary trades (newest first)</p><div class="scroll"><table id="fo-trades"></table></div>
<p class="label eyebrow" style="margin-top:12px">Wallet activity</p><pre id="fo-events" class="mono" style="max-height:220px;overflow:auto;white-space:pre-wrap;font-size:12px;margin:0"></pre>
</section>
<section class="card"><p class="label eyebrow">Trade journey</p><h2 id="cs-journey-mode">What each canary trade will do</h2><p class="sub">The exact steps a trade takes with your current settings (including unsaved edits). Check it reads the way you want before you save.</p><div id="cs-journey"></div></section>
<section class="card"><p class="label eyebrow">Presets</p><h2>Modes</h2><p class="sub">Each applies a coherent set of settings. You are asked to confirm before anything changes.</p><div id="cs-presets" class="stats"></div></section>
<div id="cs-groups"></div>
<section class="card"><div style="display:flex;gap:12px;flex-wrap:wrap;align-items:center"><button id="cs-save" onclick="canarySave()" style="padding:9px 20px;border:2px solid #000;background:#c9f24d;color:#000;cursor:pointer;font:inherit;font-weight:800">Save changes</button><button onclick="canaryReset()" style="padding:9px 20px;border:2px solid var(--rule);background:var(--surface);color:var(--ink);cursor:pointer;font:inherit;font-weight:700">Reset to deploy settings</button><span class="sub" id="cs-dirty"></span></div><div id="cs-save-note" class="sub" style="margin-top:8px"></div></section>
<section class="card"><p class="label eyebrow">Deploy</p><h2>Deploy the bot</h2>
<p class="sub">Runs the deploy command on this machine (if one is configured) and restarts it — <b>this page will disconnect</b>; reload in a minute. Normally you deploy from your Mac with <code>git pull &amp;&amp; fly deploy</code>. Restart-only settings above (route, budget, fees) take effect on the next deploy.</p>
<div style="display:flex;gap:12px;flex-wrap:wrap;align-items:center;margin:4px 0 10px"><button id="dep-go" onclick="flyDeploy()" style="padding:9px 20px;border:2px solid #000;background:#c9f24d;color:#000;cursor:pointer;font:inherit;font-weight:800">fly deploy</button><span class="sub mono" id="dep-cmd"></span></div>
<pre id="dep-log" hidden style="white-space:pre-wrap;word-break:break-word;background:var(--sunken);border:2px solid var(--rule-soft);padding:10px;max-height:320px;overflow:auto;font:500 12px/1.5 var(--mono)"></pre></section>
<section class="card"><p class="label eyebrow">1-slot probe · real money</p><h2>1-slot probe (measurement)</h2>
<p class="sub">Probe every liquid candidate: buy $25 so committed money lands, sell it back in the <b>next slot</b> (escapes the pull — every measured rug is ≥2 slots after the buy), watch ~48s and record <b>rugger</b> (tripped and dodged) or <b>survivor</b> (a pool to enter for real). Never commits. Enable with the <b>1-slot probe (measure)</b> preset or the Probe settings above (direct route only). <b>Smoke-test the next-slot sell at low cost first.</b></p>
<div id="pb-tiles" class="stats"></div>
<div style="display:flex;gap:12px;flex-wrap:wrap;align-items:center;margin:8px 0 6px"><button id="pb-one" onclick="probeOne()" style="padding:9px 20px;border:2px solid #000;background:#c9f24d;color:#000;cursor:pointer;font:inherit;font-weight:800">Execute one probe</button><button id="pb-all" onclick="probeAll()" style="padding:9px 20px;border:2px solid #000;background:#c9f24d;color:#000;cursor:pointer;font:inherit;font-weight:800">Probe every liquid pool</button><span class="sub" id="pb-one-note">Execute one probe arms a single probe, then waits. Probe every liquid pool runs continuously.</span><a href="#/pools" style="display:inline-block;padding:9px 20px;border:2px solid var(--rule);background:var(--surface);color:var(--ink);text-decoration:none;font:inherit;font-weight:700">Pool tracker →</a></div>
<div style="display:flex;gap:10px;flex-wrap:wrap;align-items:center;margin:6px 0"><input id="pb-mint" placeholder="token mint (deep pool)" style="padding:7px 9px;border:2px solid var(--rule);background:var(--surface);color:var(--ink);font:inherit;width:220px"><input id="pb-pool" placeholder="pool (optional)" style="padding:7px 9px;border:2px solid var(--rule);background:var(--surface);color:var(--ink);font:inherit;width:170px"><input id="pb-usd" type="number" value="1" min="0.1" max="25" step="any" style="padding:7px 9px;border:2px solid var(--rule);background:var(--surface);color:var(--ink);font:inherit;width:80px"><button id="pb-smoke" onclick="probeSmoke()" style="padding:9px 20px;border:2px solid var(--rule);background:var(--surface);color:var(--ink);cursor:pointer;font:inherit;font-weight:700">Smoke test</button><span class="sub" id="pb-smoke-note"></span></div>
<pre id="pb-smoke-out" hidden style="white-space:pre-wrap;word-break:break-word;background:var(--sunken);border:2px solid var(--rule-soft);padding:10px;max-height:240px;overflow:auto;font:500 12px/1.5 var(--mono)"></pre>
<div class="scroll"><table id="pb-recent"></table></div>
<p class="sub" style="margin-top:12px"><b>Wallet-pattern gate</b> — on the two-stage entry, before the second probe, it reads the pool's first-~66s trades and skips a survivor whose wallet fingerprint ranks in the riskiest k% of recent probed pools. <b>WG skipped</b> = ranked survivors it blocked; <b>fail-open</b> = let through for too little history to rank. Arm it on the Canary settings above.</p>
<div class="scroll"><table id="pb-wg"></table></div></section>
<section class="card"><p class="label eyebrow">Access</p><h2>Passkeys</h2>
<p class="sub">Sign in with FaceID, TouchID, Windows Hello or a security key instead of the shared link. Add a passkey on each device you use; the private key never leaves that device. The <code>?key=</code> link stays as a break-glass bootstrap and for recovery. Removing every passkey falls back to the link.</p>
<div style="display:flex;gap:12px;flex-wrap:wrap;align-items:center;margin:4px 0 10px"><input id="pk-label" placeholder="e.g. iPhone, MacBook" maxlength="40" style="padding:7px 9px;border:2px solid var(--rule);background:var(--surface);color:var(--ink);font:inherit;width:190px"><button id="pk-add" onclick="addPasskey()" style="padding:9px 20px;border:2px solid #000;background:#c9f24d;color:#000;cursor:pointer;font:inherit;font-weight:800">Add this device</button><span class="sub" id="pk-note"></span></div>
<div class="scroll"><table id="pk-list"></table></div></section>
</main>
<main id="v-ledger" hidden>
<div><p class="label eyebrow">Every trade of the running books</p><h1>Trade ledger</h1>
<p class="lead">Newest first. Open trades count at cost until sold; a sale with no route out counts as $0 until a later sale gets through.</p></div>
<section class="card"><div class="filters">
<select id="lf-fam" aria-label="Family"></select><select id="lf-book" aria-label="Book"></select>
<select id="lf-status" aria-label="Status"><option value="">Every status</option><option>Open</option><option>Exit blocked ($0)</option><option>Won</option><option>Lost</option></select>
<input id="lf-q" type="search" placeholder="Token or symbol" aria-label="Token or symbol"></div>
<div class="scroll"><table id="ledger"></table></div>
<p class="more"><button id="ledger-more">Show 200 more</button><span id="ledger-count" class="label muted"></span></p></section>
</main>
<main id="v-books" hidden>
<div><p class="label eyebrow">Paper books by family</p><h1>Books &amp; families</h1>
<p class="lead">A family is a group of books trading one idea with different settings. Open a family to compare its books, or a book for its own equity and trades.</p></div>
<div class="fams" id="fams"></div>
</main>
<main id="v-family" hidden>
<div><p class="label eyebrow"><a class="lk" href="#/supermeme">Supermeme</a> · <a class="lk" href="#/books">Books &amp; families</a> · family</p><h1 id="f-name"></h1><p class="lead" id="f-about"></p></div>
<div class="stats" id="f-stats"></div>
<section class="card"><p class="label eyebrow">Books</p><h2>Books in this family</h2><p class="sub">Click a book to open it.</p><div class="scroll"><table id="f-books"></table></div></section>
<section class="card chart"><p class="label eyebrow">Equity</p><h2>Equity by book</h2><p class="sub">Each book's equity after every closed trade, from $10,000.</p><div id="f-chart"></div></section>
<section class="card"><p class="label eyebrow">Trades</p><h2>Family ledger</h2><div class="scroll"><table id="f-ledger"></table></div>
<p class="more"><button id="f-more">Show 200 more</button><span id="f-count" class="label muted"></span></p></section>
</main>
<main id="v-book" hidden>
<div><p class="label eyebrow"><a class="lk" href="#/supermeme">Supermeme</a> · <a class="lk" id="b-fam" href="#/books"></a></p><h1 id="b-name"></h1><p class="lead" id="b-about"></p></div>
<div class="stats" id="b-stats"></div>
<section class="card chart"><p class="label eyebrow">Equity</p><h2>Equity curve</h2><p class="sub">Equity after every closed trade, from $10,000. Dashed: the starting $10,000.</p><div id="b-chart"></div></section>
<section class="card" id="b-gap-card"><p class="label eyebrow">Execution · last <span id="b-lh">6</span> h (launch window on the overview)</p><h2>Real against ideal</h2>
<p class="sub">This book's fills against the scorer's ideal trade on the same pools, and the flagged pools it did not buy.</p><div class="scroll"><table id="b-gap"></table></div></section>
<section class="card" id="b-swap-card" hidden><p class="label eyebrow">Real money · fill prices only</p><h2>Swap result against the twin</h2>
<p class="sub">At a cent a trade the net result is all fees and account rent, so the canary is judged on what the pool paid: sell price over buy price. The twin is the paper book it copies, on the same tokens.</p>
<div class="stats" id="b-swap-stats"></div><div class="scroll"><table id="b-swap"></table></div></section>
<section class="card"><p class="label eyebrow">Trades</p><h2>Book ledger</h2><div class="scroll"><table id="b-ledger"></table></div>
<p class="more"><button id="b-more">Show 200 more</button><span id="b-count" class="label muted"></span></p></section>
</main>
<footer>MZFq · paper trading only, no funds at risk · <span id="foot"></span></footer>
<script>
const $=id=>document.getElementById(id);
const fmt=(v,d=1,s="")=>v==null||Number.isNaN(v)?"-":(typeof v==="number"?v.toLocaleString(undefined,{minimumFractionDigits:d,maximumFractionDigits:d}):v)+s;
const sgn=(v,d=1,s="%")=>v==null||Number.isNaN(v)?"-":(v>0?"+":v<0?"−":"")+Math.abs(v).toLocaleString(undefined,{minimumFractionDigits:d,maximumFractionDigits:d})+s;
const cls=v=>v==null?"":v>0?"pos":v<0?"neg":"";
const esc=t=>String(t??"").replace(/[&<>"]/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c]));
const mean=a=>a.length?a.reduce((x,y)=>x+y,0)/a.length:null;
/* mean trade weighted by size: total P&L / total cost (a plain average counts a $25 trade like a $250 one) */
const wmean=tr=>{const c=tr.reduce((a,x)=>a+(x.cost||0),0);return c?100*tr.reduce((a,x)=>a+x.pnl,0)/c:null};
const median=a=>{if(!a.length)return null;const b=[...a].sort((x,y)=>x-y),m=b.length>>1;return b.length%2?b[m]:(b[m-1]+b[m])/2};
const S={drBook:0,drift:null,driftEnabled:false,ipo:null,ipoEnabled:false,shBook:"main",market:null,marketEnabled:false,shorts:null,shortsEnabled:false,pos:new Map(),launch:new Map(),books:[],fams:[],cash:10000,stuck:0,pc:[],lc:[],skew:0,health:null,extra:null,feints:[],canary:false,canaryHalted:false,wallets:null,pools:null,cset:null,csetLoading:false};
let sortKey="return_pct",sortDir=-1,win=21600,pending=false;
const R={v:"overview",arg:null},LIM={ledger:200,b:200,f:200};
const now=()=>Date.now()/1000-S.skew;
const obj=(cols,row)=>{const o={};cols.forEach((c,i)=>o[c]=row[i]);return o};
const bookLink=n=>`<a class="lk book" href="#/book/${encodeURIComponent(n)}">${esc(n)}</a>`;
const famLink=n=>`<a class="lk" href="#/family/${encodeURIComponent(n)}">${esc(n)}</a>`;
const famOf=n=>(S.books.find(b=>b.name===n)||{}).family||"";
const when=ts=>{const d=new Date(ts*1000);return d.toISOString().slice(5,10)+" "+d.toISOString().slice(11,19)};
const dur=s=>s==null?"-":s<90?Math.round(s)+"s":s<5400?Math.round(s/60)+"m":(s/3600).toFixed(1)+"h";
function merge(d){if(d.now)S.skew=Date.now()/1000-d.now;
(d.positions||[]).forEach(r=>{const o=obj(S.pc,r);S.pos.set(o.id,o)});
(d.launch||[]).forEach(r=>{const o=obj(S.lc,r);S.launch.set(o.pool,o)});
if("health" in d&&d.health)S.health=d.health}
/* one trade: status and result; stuck = no route out for S.stuck seconds, valued at $0 */
function trade(p,t){const cost=p.cost_usd||0,real=p.realized_usd||0;let st,pnl=null,end=null;
if(p.closed_at){end=p.closed_at;pnl=real-cost;st=pnl>0?"Won":"Lost"}
else if(p.blocked_since&&t-p.blocked_since>=S.stuck){end=p.blocked_since+S.stuck;pnl=real-cost;st="Exit blocked ($0)"}
else if(p.blocked_since){st="Exit blocked"}else{st="Open"}
return{id:p.id,book:p.strategy,sym:p.symbol||(p.token||"").slice(0,6),token:p.token,opened:p.opened_at,end,cost,pnl,
pct:pnl==null||!cost?null:100*pnl/cost,st,reason:p.exit_reason,held:(end||t)-p.opened_at,open:!p.closed_at&&st!=="Exit blocked ($0)",real,p}}
function trades(pred){const t=now(),out=[];for(const p of S.pos.values()){const x=trade(p,t);if(!pred||pred(x))out.push(x)}
return out.sort((a,b)=>b.opened-a.opened)}
function bookStats(b){const t=now(),c=b.cash||S.cash;let equity=c,open=0,started=null;const tr=[];
for(const p of S.pos.values()){if(p.strategy!==b.name)continue;started=started==null?p.opened_at:Math.min(started,p.opened_at);
const x=trade(p,t);
if(x.end!=null){tr.push({t:x.end,ret:x.cost?x.pnl/x.cost:0,pnl:x.pnl,cost:x.cost});equity+=x.pnl}
else{open++;equity+=x.real+(p.qty||0)*(p.entry_price||0)-x.cost}}
tr.sort((x,y)=>x.t-y.t);let eq=c,peak=c,dd=0;const pts=started==null?[]:[[started,c]];
for(const x of tr){eq+=x.pnl;peak=Math.max(peak,eq);dd=Math.max(dd,(peak-eq)/peak);pts.push([x.t,eq])}
const rets=tr.map(x=>x.ret*100),gain=tr.filter(x=>x.pnl>0).reduce((a,x)=>a+x.pnl,0),loss=-tr.filter(x=>x.pnl<0).reduce((a,x)=>a+x.pnl,0);
const rugs=tr.filter(x=>x.ret<=-0.8).length;
return{name:b.name,family:b.family,hold_min:b.hold_min,cash:c,started,equity,return_pct:(equity/c-1)*100,trades:tr.length,open,
win_rate:tr.length?tr.filter(x=>x.ret>0).length/tr.length:null,median_pct:median(rets),mean_pct:wmean(tr),eq_mean_pct:mean(rets),
profit_factor:loss>0?gain/loss:null,rug_pct:tr.length?100*rugs/tr.length:null,max_drawdown_pct:100*dd,
last_hour:tr.filter(x=>x.t>t-3600).length,tr,pts,gain,loss,rugs}}
const COLS=[["name","Book",0],["hold_min","Hold",0],["equity","Equity $",0],["return_pct","Return",2],["trades","Trades",0],["open","Open",0],["win_rate","Win",2],["median_pct","Median",1],["mean_pct","Mean",1],["profit_factor","PF",2],["rug_pct","Rugged",0],["max_drawdown_pct","Max DD",1]];
function booksTable(id,list){const rows=[...list].sort((a,b)=>{const x=a[sortKey],y=b[sortKey];return (x==null)-(y==null)||(x<y?-1:x>y?1:0)*sortDir});
const leader=list.filter(b=>b.trades>0).sort((a,b)=>b.return_pct-a.return_pct)[0];const exp=(S.extra&&S.extra.expected)||{};
let h="<tr>"+COLS.map(c=>`<th data-k="${c[0]}">${c[1]}${sortKey===c[0]?(sortDir<0?" ↓":" ↑"):""}</th>`).join("")+"</tr>";
for(const b of rows){h+=`<tr class="${leader&&b.name===leader.name?"lead-row":""}" title="${esc(exp[b.name]||"")}">`+COLS.map(([k,,d])=>{const v=b[k];
if(k==="name")return`<td>${bookLink(v)}</td>`;if(k==="hold_min")return`<td>${fmt(v,0)}m</td>`;if(k==="equity")return`<td>${fmt(v,0)}</td>`;
if(["return_pct","median_pct","mean_pct"].includes(k))return`<td class="${cls(v)}">${sgn(v,d)}</td>`;
if(k==="rug_pct"||k==="max_drawdown_pct")return`<td>${fmt(v,d,"%")}</td>`;return`<td>${fmt(v,d)}</td>`}).join("")+"</tr>"}
$(id).innerHTML=h;$(id).querySelectorAll("th").forEach(th=>th.onclick=()=>{const k=th.dataset.k;sortDir=sortKey===k?-sortDir:-1;sortKey=k;render()});
return leader}
function tiles(id,items){$(id).innerHTML=items.map(([l,v,h,lime,nm])=>`<div class="stat${lime?" lime":""}"><span class="label">${l}</span><span class="v num${nm?" nm":""}">${v}</span><span class="h">${h||""}</span></div>`).join("")}
function renderOverview(){const all=S.books.map(bookStats);const leader=booksTable("books",all);
if(leader){$("s-lead").innerHTML=bookLink(leader.name);$("s-lead-h").textContent=`${sgn(leader.return_pct,2)} on ${leader.trades} trades`}
const pnl=all.reduce((a,b)=>a+b.equity-b.cash,0);$("s-pnl").innerHTML=`<span class="${cls(pnl)}">${sgn(pnl,0,"")}</span>`;
$("s-pnl-h").textContent=`$ across ${all.length} books`;$("s-trades").textContent=fmt(all.reduce((a,b)=>a+b.trades,0),0);
$("s-trades-h").textContent=`${all.reduce((a,b)=>a+b.open,0)} open now`;$("s-rate").textContent=fmt(all.reduce((a,b)=>a+b.last_hour,0),0);renderLaunch()}
function group(rs){const r=rs.map(x=>x.ret*100);return{n:r.length,mean:mean(r),median:median(r),win:r.length?100*r.filter(x=>x>0).length/r.length:null,
rug:r.length?100*rs.filter(x=>x.ret<=-0.999).length/r.length:null,big:r.length?100*rs.filter(x=>x.ret>=0.5).length/r.length:null}}
const doneIn=()=>{const t=now();return[...S.launch.values()].filter(x=>x.decided_ts>=t-win&&x.liquid&&x.ret!=null)};
function gapRow(b,done){const t=now(),ideal=done.filter(x=>x.flags.includes(b.flag)),byTok=new Map(ideal.map(x=>[x.token,x]));
const mine=[...S.pos.values()].filter(p=>p.strategy===b.name&&p.closed_at&&p.opened_at>=t-win&&byTok.has(p.token));
const held=new Set([...S.pos.values()].filter(p=>p.strategy===b.name).map(p=>p.token));
const real=mine.map(p=>100*(p.realized_usd/p.cost_usd-1)),idl=mine.map(p=>100*byTok.get(p.token).ret),missed=ideal.filter(x=>!held.has(x.token)).map(x=>100*x.ret);
if(!mine.length&&!missed.length)return"";const gap=mine.length?mean(real)-mean(idl):null;
return`<tr><td>${bookLink(b.name)}</td><td>${mine.length}</td><td class="${cls(mean(real))}">${sgn(mean(real))}</td><td>${sgn(mean(idl))}</td><td class="${cls(gap)}">${sgn(gap,1," pts")}</td><td>${missed.length}</td><td>${sgn(mean(missed))}</td></tr>`}
const GAPHEAD="<tr><th>Book</th><th>Trades</th><th>Real</th><th>Ideal</th><th>Gap</th><th>Missed</th><th>Missed ideal</th></tr>";
function renderLaunch(){const done=doneIn();const label=win>=86400?"24":String(win/3600);$("lh").textContent=$("lh2").textContent=label;
const flags=[];const byFlag={};for(const b of S.books)if(b.flag){(byFlag[b.flag]=byFlag[b.flag]||[]).push(b.name);if(!flags.includes(b.flag))flags.push(b.flag)}
let h="<tr><th>Group</th><th>Trades</th><th>Mean</th><th>Median</th><th>Win</th><th>Rugged</th><th>+50%</th></tr>";
const line=(name,g)=>`<tr><td>${name}</td><td>${fmt(g.n,0)}</td><td class="${cls(g.mean)}">${sgn(g.mean)}</td><td>${sgn(g.median)}</td><td>${fmt(g.win,0,"%")}</td><td>${fmt(g.rug,0,"%")}</td><td>${fmt(g.big,0,"%")}</td></tr>`;
h+=line("Every liquid pool",group(done));
for(const f of flags)h+=line(byFlag[f].map(bookLink).join(", "),group(done.filter(x=>x.flags.includes(f))));
$("outcomes").innerHTML=h;$("gaps").innerHTML=GAPHEAD+S.books.filter(b=>b.flag).map(b=>gapRow(b,done)).join("")}
/* ledger */
const STAG={"Open":"lime","Exit blocked":"warn","Exit blocked ($0)":"neg","Won":"","Lost":""};
function ledgerTable(id,rows,limit,showBook){let h=`<tr><th>Bought (UTC)</th>${showBook?'<th class="l">Book</th>':""}<th class="l">Token</th><th class="l">Status</th><th>Result</th><th>Result $</th><th>Held</th><th>Cost $</th><th>Exit</th></tr>`;
for(const x of rows.slice(0,limit)){const tok=x.token?`<a class="lk" href="https://dexscreener.com/solana/${encodeURIComponent(x.token)}" target="_blank" rel="noopener" title="${esc(x.token)}">${esc(x.sym)}</a>`:esc(x.sym);
h+=`<tr><td class="mono">${when(x.opened)}</td>${showBook?`<td class="l">${bookLink(x.book)}</td>`:""}<td class="l">${tok}</td><td class="l"><span class="tag sm ${STAG[x.st]}">${esc(x.st)}</span></td>`+
`<td class="${cls(x.pct)}">${sgn(x.pct)}${x.p.swap_ret==null?"":`<br><span class="muted" title="fill prices only, fees and rent left out">swap ${sgn(100*x.p.swap_ret)}</span>`}</td><td class="${cls(x.pnl)}">${x.pnl==null?"-":sgn(x.pnl,2,"")}</td><td>${dur(x.held)}</td><td>${fmt(x.cost,2)}</td><td class="muted">${esc((x.reason||"").replace(/_/g," "))}</td></tr>`}
$(id).innerHTML=h;return rows.length}
const STATUS_OK=(x,st)=>!st||x.st===st;
function fillSelects(){const fs=$("lf-fam"),bs=$("lf-book"),fv=fs.value,bv=bs.value;
fs.innerHTML='<option value="">Every family</option>'+S.fams.map(f=>`<option ${f.name===fv?"selected":""}>${esc(f.name)}</option>`).join("");
bs.innerHTML='<option value="">Every book</option>'+S.books.filter(b=>!fs.value||b.family===fs.value).map(b=>`<option ${b.name===bv?"selected":""}>${esc(b.name)}</option>`).join("")}
function renderLedger(){const f=$("lf-fam").value,b=$("lf-book").value,st=$("lf-status").value,q=$("lf-q").value.trim().toLowerCase();
const rows=trades(x=>(!f||famOf(x.book)===f)&&(!b||x.book===b)&&STATUS_OK(x,st)&&(!q||(x.sym||"").toLowerCase().includes(q)||(x.token||"").toLowerCase().includes(q)));
const n=ledgerTable("ledger",rows,LIM.ledger,true);$("ledger-count").textContent=`${Math.min(n,LIM.ledger)} of ${n} trades`;$("ledger-more").hidden=n<=LIM.ledger}
/* equity chart: one line per series, inline SVG, ink tones and dash patterns (lime is never a line) */
const STY=[["var(--ink)",""],["var(--ink)","6 4"],["var(--ink-2)",""],["var(--ink-2)","6 4"],["var(--ink-3)",""],["var(--ink-3)","2 3"],["var(--ink-2)","2 3"],["var(--ink)","2 3"]];
function chart(id,series,base=S.cash,empty="No closed trades yet."){series=series.filter(s=>s.pts.length>1);if(!series.length){$(id).innerHTML=`<p class="sub">${esc(empty)}</p>`;return}
const W=800,H=260,L=72,Rr=12,T=12,B=28;let x0=Infinity,x1=-Infinity,y0=base,y1=base;
for(const s of series)for(const[x,y]of s.pts){x0=Math.min(x0,x);x1=Math.max(x1,x);y0=Math.min(y0,y);y1=Math.max(y1,y)}
if(x1<=x0)x1=x0+1;const pad=(y1-y0)*0.08||50;y0-=pad;y1+=pad;
const X=x=>L+(x-x0)/(x1-x0)*(W-L-Rr),Y=y=>T+(y1-y)/(y1-y0)*(H-T-B);
let g=`<svg viewBox="0 0 ${W} ${H}" preserveAspectRatio="none" role="img" aria-label="Equity curve">`;
g+=`<line x1="${L}" x2="${W-Rr}" y1="${Y(base)}" y2="${Y(base)}" style="stroke:var(--rule-soft);stroke-width:1.5" stroke-dasharray="5 5" vector-effect="non-scaling-stroke"/>`;
g+=`<line x1="${L}" x2="${L}" y1="${T}" y2="${H-B}" style="stroke:var(--rule);stroke-width:2" vector-effect="non-scaling-stroke"/><line x1="${L}" x2="${W-Rr}" y1="${H-B}" y2="${H-B}" style="stroke:var(--rule);stroke-width:2" vector-effect="non-scaling-stroke"/>`;
const ys=[];for(const v of[base,y1-pad,y0+pad]){if(ys.some(y=>Math.abs(y-Y(v))<14))continue;ys.push(Y(v));g+=`<text class="ax" x="${L-6}" y="${Y(v)+4}" text-anchor="end">${fmt(v,0)}</text>`}
g+=`<text class="ax" x="${L}" y="${H-8}">${when(x0).slice(0,11)}</text><text class="ax" x="${W-Rr}" y="${H-8}" text-anchor="end">${when(x1).slice(0,11)}</text>`;
series.forEach((s,i)=>{const[c,d]=STY[i%STY.length];g+=`<polyline fill="none" style="stroke:${c};stroke-width:2" ${d?`stroke-dasharray="${d}"`:""} vector-effect="non-scaling-stroke" points="${s.pts.map(([x,y])=>X(x).toFixed(1)+","+Y(y).toFixed(1)).join(" ")}"><title>${esc(s.name)}</title></polyline>`});
g+="</svg>";if(series.length>1)g+='<div class="legend">'+series.map((s,i)=>{const[c,d]=STY[i%STY.length];return`<span><svg viewBox="0 0 28 8"><line x1="0" x2="28" y1="4" y2="4" style="stroke:${c};stroke-width:2" ${d?`stroke-dasharray="${d}"`:""}/></svg>${esc(s.name)}${s.ret==null?"":" "+sgn(s.ret,1)}</span>`}).join("")+"</div>";
$(id).innerHTML=g}
/* families index, family view, book view */
function famStats(list){const tr=list.flatMap(b=>b.tr),rets=tr.map(x=>x.ret*100),pnl=list.reduce((a,b)=>a+b.equity-b.cash,0);
return{pnl,trades:tr.length,open:list.reduce((a,b)=>a+b.open,0),win:tr.length?100*tr.filter(x=>x.ret>0).length/tr.length:null,mean:wmean(tr),median:median(rets),
rug:tr.length?100*tr.filter(x=>x.ret<=-0.8).length/tr.length:null,best:[...list].filter(b=>b.trades).sort((a,b)=>b.return_pct-a.return_pct)[0]}}
function renderFams(){const all=S.books.map(bookStats);
$("fams").innerHTML=S.fams.map(f=>{const list=all.filter(b=>b.family===f.name);if(!list.length)return"";const s=famStats(list);
return`<section class="card"><p class="label eyebrow">Family · ${list.length} book${list.length>1?"s":""}</p><h2>${famLink(f.name)}</h2><p class="sub">${esc(f.about)}</p>`+
`<p class="sub"><b class="${cls(s.pnl)}">${sgn(s.pnl,0," $")}</b> · ${fmt(s.trades,0)} trades · mean ${sgn(s.mean)} · rugged ${fmt(s.rug,0,"%")}</p>`+
`<div class="scroll"><table class="mini"><tr><th>Book</th><th>Return</th><th>Trades</th><th>Mean</th></tr>`+
list.sort((a,b)=>b.return_pct-a.return_pct).map(b=>`<tr><td>${bookLink(b.name)}</td><td class="${cls(b.return_pct)}">${sgn(b.return_pct,2)}</td><td>${fmt(b.trades,0)}</td><td class="${cls(b.mean_pct)}">${sgn(b.mean_pct)}</td></tr>`).join("")+"</table></div></section>"}).join("")}
function renderFamily(name){const fam=S.fams.find(f=>f.name===name)||{name,about:""};const list=S.books.filter(b=>b.family===name).map(bookStats);
$("f-name").textContent=name;$("f-about").textContent=fam.about;const s=famStats(list);
tiles("f-stats",[["Leading book",s.best?bookLink(s.best.name):"-",s.best?`${sgn(s.best.return_pct,2)} on ${s.best.trades} trades`:"",true,true],
["P&amp;L, family",`<span class="${cls(s.pnl)}">${sgn(s.pnl,0,"")}</span>`,`$ across ${list.length} books`],
["Closed trades",fmt(s.trades,0),`${s.open} open now`],["Mean trade",`<span class="${cls(s.mean)}">${sgn(s.mean)}</span>`,`median ${sgn(s.median)} · win ${fmt(s.win,0,"%")}`],
["Rugged",fmt(s.rug,0,"%"),"closed at −80% or worse"]]);
booksTable("f-books",list);chart("f-chart",list.map(b=>({name:b.name,pts:b.pts,ret:b.return_pct})),list.length?list[0].cash:S.cash);
const names=new Set(list.map(b=>b.name)),rows=trades(x=>names.has(x.book));const n=ledgerTable("f-ledger",rows,LIM.f,true);
$("f-count").textContent=`${Math.min(n,LIM.f)} of ${n} trades`;$("f-more").hidden=n<=LIM.f}
function renderBook(name){const b=S.books.find(x=>x.name===name);if(!b){$("b-name").textContent=name;$("b-about").textContent="This book is not running.";return}
const s=bookStats(b),exp=(S.extra&&S.extra.expected)||{};$("b-name").textContent=name;$("b-fam").textContent=b.family;$("b-fam").href="#/family/"+encodeURIComponent(b.family);
$("b-about").textContent=exp[name]||`Hold ${fmt(b.hold_min,0)} min.`;
tiles("b-stats",[["Equity",fmt(s.equity,0),`return <b>${sgn(s.return_pct,2)}</b> · max drawdown ${fmt(s.max_drawdown_pct,1,"%")}`,true],
["Closed trades",fmt(s.trades,0),`${s.open} open now · ${s.last_hour} in the past hour`],
["Mean trade",`<span class="${cls(s.mean_pct)}">${sgn(s.mean_pct)}</span>`,`per $ traded · equal-weight ${sgn(s.eq_mean_pct)} · median ${sgn(s.median_pct)} · win ${fmt(s.win_rate==null?null:100*s.win_rate,0,"%")}`],
["Profit factor",fmt(s.profit_factor,2),`won ${fmt(s.gain,0)} $ · lost ${fmt(s.loss,0)} $`],["Rugged",fmt(s.rug_pct,0,"%"),`${s.rugs} trade${s.rugs===1?"":"s"} at −80% or worse`]]);
chart("b-chart",[{name,pts:s.pts,ret:s.return_pct}],s.cash);
if(b.flag){$("b-gap-card").hidden=false;$("b-lh").textContent=win>=86400?"24":String(win/3600);$("b-gap").innerHTML=GAPHEAD+(gapRow(b,doneIn())||'<tr><td class="muted">No finished trades in the window.</td></tr>')}else $("b-gap-card").hidden=true;
$("b-swap-card").hidden=!b.twin;if(b.twin)swapCard(b);
const rows=trades(x=>x.book===name);const n=ledgerTable("b-ledger",rows,LIM.b,false);$("b-count").textContent=`${Math.min(n,LIM.b)} of ${n} trades`;$("b-more").hidden=n<=LIM.b}
/* the canary judged on fill prices against its paper twin on the same tokens */
function swapCard(b){const t=now(),tw=new Map();
for(const p of S.pos.values())if(p.strategy===b.twin){const x=trade(p,t);if(x.pct!=null)tw.set(p.token,x)}
const rows=trades(x=>x.book===b.name&&x.p.swap_ret!=null);const sw=[],tv=[],gap=[];
let h=`<tr><th>Bought (UTC)</th><th class="l">Token</th><th>Canary swap</th><th>Twin result</th><th>Gap</th><th>Canary net</th><th>Net $</th></tr>`;
for(const x of rows){const s=100*x.p.swap_ret,w=tw.get(x.token),wp=w?w.pct:null;sw.push(s);if(wp!=null){tv.push(wp);gap.push(s-wp)}
if(sw.length>LIM.b)continue;
h+=`<tr><td class="mono">${when(x.opened)}</td><td class="l">${esc(x.sym)}</td><td class="${cls(s)}">${sgn(s)}</td><td class="${cls(wp)}">${sgn(wp)}</td><td class="${cls(wp==null?null:s-wp)}">${wp==null?"-":sgn(s-wp)}</td><td class="muted">${sgn(x.pct)}</td><td class="muted">${x.pnl==null?"-":sgn(x.pnl,2,"")}</td></tr>`}
const rug=sw.filter(v=>v<=-80).length;
tiles("b-swap-stats",[["Canary swap",`<span class="${cls(mean(sw))}">${sgn(mean(sw))}</span>`,`mean of ${sw.length} sold · median ${sgn(median(sw))}`],
["Twin, same tokens",`<span class="${cls(mean(tv))}">${sgn(mean(tv))}</span>`,`${tv.length} matched`],
["Gap",`<span class="${cls(mean(gap))}">${sgn(mean(gap))}</span>`,`canary swap minus twin · median ${sgn(median(gap))}`],
["Rugged (swap)",fmt(sw.length?100*rug/sw.length:null,0,"%"),`${rug} sold at −80% or worse`]]);
$("b-swap").innerHTML=rows.length?h:'<tr><td class="muted">No sold canary trades yet.</td></tr>'}
/* programs: Supermeme (all books) and MZF Short Only (the shortbook app's feed) */
function memeTotals(){const all=S.books.map(bookStats),tr=all.flatMap(b=>b.tr),pnl=all.reduce((a,b)=>a+b.equity-b.cash,0);
return{all,pnl,cap:all.reduce((a,b)=>a+b.cash,0),trades:tr.length,open:all.reduce((a,b)=>a+b.open,0),mean:wmean(tr),last_hour:all.reduce((a,b)=>a+b.last_hour,0)}}
function shortsState(){if(!S.shortsEnabled)return["off","Not connected: set TB_SHORTBOOK_FEED_URL on the Supermeme app."];
if(!S.shorts||S.shorts.nav_usd==null)return["wait",S.shorts&&S.shorts.error?`Short book unreachable: ${S.shorts.error}`:"Waiting for the short book's first update."];
if(S.shorts.stale)return["stale",`Showing the last update from ${when(S.shorts.fetched_ts||S.shorts.built_ts)} UTC: the short book is unreachable (${S.shorts.error||"no answer"}).`];
if(!S.shorts.healthy)return["stale","The short book's loop looks stalled (its heartbeat is old)."];
const vd=S.shorts.venues_down||[];if(vd.length)return["stale",`Venue down, new listings there can be missed: ${vd.map(v=>`${v.venue} (since ${when(v.since_ts)} UTC, ${fmt(v.down_min,0)} min)`).join(", ")}.`];return["ok",""]}
function shortStats(){const f=S.shorts;if(!f||f.nav_usd==null)return null;const cl=f.closed||[],rets=cl.map(p=>p.pnl_pct).filter(x=>x!=null);
return{nav:f.nav_usd,pnl:f.nav_usd-f.start_usd,ret:f.return_pct,open:(f.open||[]).length,exposure:(f.open||[]).reduce((a,p)=>a+p.size_usd,0),
closed:f.closed_total||0,mean:mean(rets),dd:f.max_drawdown_pct,pending:f.pending}}
function renderPrograms(){const m=memeTotals(),sh=shortStats(),[st,msg]=shortsState();
const comb=m.pnl+(sh?sh.pnl:0);
tiles("p-stats",[["P&amp;L, all programs",`<span class="${cls(comb)}">${sgn(comb,0,"")}</span>`,"$, paper",true],
["Supermeme",`<span class="${cls(m.pnl)}">${sgn(m.pnl,0,"")}</span>`,`$ on ${fmt(m.cap,0)} $ across ${m.all.length} books`],
["MZF Short Only",sh?`<span class="${cls(sh.pnl)}">${sgn(sh.pnl,0,"")}</span>`:"-",sh?`$ on ${fmt(S.shorts.start_usd,0)} $ · NAV ${fmt(sh.nav,0)}`:esc(msg)],
["Trades, last hour",fmt(m.last_hour,0),"Supermeme books (shorts hold 7 days)"]]);
const fams=S.fams.map(f=>{const list=m.all.filter(b=>b.family===f.name);if(!list.length)return"";const s=famStats(list);
return`<tr><td>${famLink(f.name)}</td><td>${list.length}</td><td class="${cls(s.pnl)}">${sgn(s.pnl,0,"")}</td><td>${fmt(s.trades,0)}</td><td class="${cls(s.mean)}">${sgn(s.mean)}</td></tr>`}).join("");
const meme=`<section class="card prog"><p class="label eyebrow">Program · Solana launch books</p><h2><a href="#/supermeme">Supermeme</a></h2>
<p class="sub">Paper books buying hand-made Solana pools seconds to minutes after launch, out within minutes. ${m.all.length} books in ${S.fams.filter(f=>m.all.some(b=>b.family===f.name)).length} families.</p>
<div class="kv"><div><span>P&amp;L $</span><b class="${cls(m.pnl)}">${sgn(m.pnl,0,"")}</b></div><div><span>Return on capital</span><b class="${cls(m.pnl)}">${sgn(m.cap?100*m.pnl/m.cap:null,2)}</b></div>
<div><span>Closed trades</span><b>${fmt(m.trades,0)}</b></div><div><span>Mean trade</span><b class="${cls(m.mean)}">${sgn(m.mean)}</b></div><div><span>Open now</span><b>${fmt(m.open,0)}</b></div></div>
<div class="scroll"><table class="mini"><tr><th>Family</th><th>Books</th><th>P&amp;L $</th><th>Trades</th><th>Mean</th></tr>${fams}</table></div>
<p class="more"><a class="lk" href="#/books">Books &amp; families</a> · <a class="lk" href="#/ledger">Trade ledger</a></p></section>`;
let shorts=`<section class="card prog"><p class="label eyebrow">Program · centralised-exchange shorts</p><h2><a href="#/shorts">MZF Short Only</a></h2>
<p class="sub">Short-only strategies on perps. Strategy 1 shorts new exchange listings at the listing hour and covers after 7 days.</p>`;
if(st!=="ok")shorts+=`<p class="note">${esc(msg)}</p>`;
if(sh){const strat=(S.shorts.strategies||[])[0]||{groups:{}};
shorts+=`<div class="kv"><div><span>NAV $</span><b>${fmt(sh.nav,0)}</b></div><div><span>Return</span><b class="${cls(sh.ret)}">${sgn(sh.ret,2)}</b></div>
<div><span>Open shorts</span><b>${fmt(sh.open,0)}</b></div><div><span>Closed shorts</span><b>${fmt(sh.closed,0)}</b></div><div><span>Max drawdown</span><b>${fmt(sh.dd==null?null:-sh.dd,1,"%")}</b></div></div>
<div class="scroll"><table class="mini"><tr><th>${esc(strat.name||"Strategy")}</th><th>Open</th><th>Closed</th><th>Mean</th><th>Research</th></tr>`+
Object.entries(strat.groups||{}).map(([g,v])=>`<tr><td>${esc(g)}</td><td>${v.open}</td><td>${v.closed}</td><td class="${cls(v.mean_pct)}">${sgn(v.mean_pct)}</td><td>${sgn(v.research_pct)}</td></tr>`).join("")+
`</table></div>`}
shorts+=`<p class="more"><a class="lk" href="#/shorts">Open MZF Short Only</a></p></section>`;
const I=S.ipo,io=I&&I.rows?I.rows.filter(r=>r.state==="open"):[],iu=I&&I.rows?I.rows.filter(r=>r.state==="upcoming"):[],[ist,imsg]=ipoState();
const ipo=`<section class="card prog"><p class="label eyebrow">Program · US equity shorts · paper</p><h2><a href="#/ipo">IPO shorts</a></h2>
<p class="sub">Shorts US IPOs of $500M+ at day 63, covers at day 126, hedged with a long QQQ leg. Live IBKR borrow logged daily.</p>${ist==="ok"?"":`<p class="note">${esc(imsg)}</p>`}
${I&&I.rows?`<div class="kv"><div><span>Open</span><b>${io.length}</b></div><div><span>Open P&amp;L b5 $</span><b class="${cls(I.open_pnl_b5_usd)}">${sgn(I.open_pnl_b5_usd,0,"")}</b></div><div><span>Hedged $</span><b class="${cls(I.open_pnl_hedged_b5_usd)}">${sgn(I.open_pnl_hedged_b5_usd,0,"")}</b></div><div><span>Upcoming</span><b>${iu.length}</b></div><div><span>Next entry</span><b>${iu.length?esc(iu[0].t)+" ~"+iu[0].est_entry:"-"}</b></div></div>`:""}
<p class="more"><a class="lk" href="#/ipo">Open IPO shorts</a></p></section>`;
$("progs").innerHTML=meme+shorts+ipo}
const days=s=>s==null?"-":(s/86400).toFixed(1)+"d";
function renderShortLev(){const V=S.shorts&&S.shorts.leverage;if(!V||!V.profiles){$("sh-lev").innerHTML=`<tr><td class="muted">${V&&V.error?esc(V.error):"No leverage profiles yet."}</td></tr>`;$("sh-levchart").innerHTML="";return}
const n=(x,d=2)=>x==null?"-":fmt(x,d),bc=V.backtest_cols||[["Backtest Sharpe",""],["DD","%"],["1y median","+%"],["P(DD>30%)","%"]],
bv=(x,u)=>x==null?"-":u===""?n(x):u==="+%"?(x>0?"+":"")+x+"%":x+"%",BL=' style="border-left:2px solid var(--rule)"';
{const e=$("sh-lsub");if(!e.dataset.base)e.dataset.base=e.textContent.replace(/ Backtest column.*$/,"");e.textContent=e.dataset.base+" "+(V.backtest_note||"Backtest column: half the historical edge, $1M.")}
$("sh-lev").innerHTML='<tr><th class="l">Leverage</th><th>NAV $</th><th>Return</th><th>Max DD</th><th>Sharpe</th><th>Shorts</th><th>Liquidated</th><th>Mean on margin</th><th>Win</th><th>Gross</th>'+bc.map((c,i)=>`<th${i?"":BL}>${esc(c[0])}</th>`).join("")+'</tr>'+
V.profiles.map(p=>{const b=(V.backtest||{})[String(p.lev)];return`<tr><td class="l book">${p.lev}x</td><td>${fmt(p.nav_usd,0)}</td><td class="${cls(p.return_pct)}">${sgn(p.return_pct,2)}</td><td>${fmt(-p.max_drawdown_pct,1,"%")}</td><td>${n(p.sharpe)}</td><td>${p.shorts}</td><td>${p.liquidated}</td><td class="${cls(p.mean_on_margin_pct)}">${sgn(p.mean_on_margin_pct)}</td><td>${p.win_pct==null?"-":fmt(p.win_pct,0,"%")}</td><td>${p.gross_x==null?"-":n(p.gross_x)+"x"}</td>`+
bc.map((c,i)=>`<td${i?"":BL}>${b?bv(b[i],c[1]):"-"}</td>`).join("")+"</tr>"}).join("");
chart("sh-levchart",V.profiles.map(p=>({name:p.lev+"x",pts:p.equity||[],ret:p.return_pct})),V.start_usd)}
function renderShortMarket(){const M=S.shorts&&S.shorts.market,sel=$("sh-mh");if(!M||!M.horizons){$("sh-market").innerHTML=`<tr><td class="muted">${M&&M.error?esc(M.error):"No market analysis yet (the short book fills prices for every listing as horizons come due)."}</td></tr>`;$("sh-mgap").textContent="";return}
const hs=Object.keys(M.horizons);if(sel.options.length!==hs.length){const cur=sel.value||"168";sel.innerHTML=hs.map(h=>`<option value="${h}"${h===cur?" selected":""}>${h==="168"?"7 days (the book's hold)":h==="72"?"3 days":h==="24"?"24 hours":h+" hour"}</option>`).join("");sel.onchange=renderShorts}
const hz=M.horizons[sel.value]||M.horizons[hs[hs.length-1]],pc=v=>v==null?"-":`<span class="${cls(v)}">${sgn(v)}</span>`,ci=c=>c?`<span class="mono">${sgn(c[0],1)} .. ${sgn(c[1],1)}</span>`:"-";
const sec=t=>`<tr><td class="l muted" colspan="7" style="border-top:2px solid var(--rule)">${t}</td></tr>`,row=(k,v,b)=>`<tr${b?' style="font-weight:700"':""}><td class="l book">${esc(k)}</td><td>${fmt(v.n||0,0)}</td><td>${pc(v.mean_pct)}</td><td>${pc(v.median_pct)}</td><td>${v.n?fmt(v.win_pct,0,"%"):"-"}</td><td>${v.n?pc(v.worst_pct):"-"}</td><td>${ci(v.ci90)}</td></tr>`;
const part=o=>Object.entries(o||{}).map(([k,v])=>row(k,v)).join("");
$("sh-market").innerHTML='<tr><th class="l">Group</th><th>n</th><th>Mean</th><th>Median</th><th>Win</th><th>Worst</th><th>90% CI of mean</th></tr>'+
Object.entries(hz.groups).map(([k,v])=>row(k,v,true)).join("")+sec("Skipped, by reason (short)")+part(hz.skip_reasons)+sec("Every listing by kind (short)")+part(hz.kinds)+sec("Every listing by venue (short)")+part(hz.venues);
const g=(t,x)=>x?`${t} ${sgn(x.pts,1," pts")} (90% CI ${sgn(x.ci90[0],1)} .. ${sgn(x.ci90[1],1)})`:"";const r=M.picks_real||{};
$("sh-mgap").textContent=[g("Picks minus skipped:",hz.picks_vs_skipped),g("Picks minus every listing:",hz.picks_vs_every),r.n?`Picks' real book result: ${r.n} closed, mean ${sgn(r.mean_pct)} (perp fills, fees, funding).`:""].filter(Boolean).join(" · ")}
/* MZFq funding drift paper books (12-09) */
function driftState(){if(!S.driftEnabled)return["off","Not connected: set TB_DRIFT_FEED_URL on the Supermeme app."];
if(!S.drift||!S.drift.books)return["wait",S.drift&&S.drift.error?`Drift feed unreachable: ${S.drift.error}`:"Waiting for the drift trader's first update."];
if(S.drift.stale)return["stale",`Showing the last update from ${when(S.drift.fetched_ts||S.drift.built_ts)} UTC: the drift feed is unreachable (${S.drift.error||"no answer"}).`];return["ok",""]}
function drRun(b){return !b.exists?'<span class="tag sm">not started</span>':b.running?'<span class="tag sm lime">running</span>':`<span class="tag sm neg">stopped</span>`}
const drSide=s=>s>0?"long":s<0?"short":"-";
function renderDrift(){const[st,msg]=driftState();$("dr-note").innerHTML=st==="ok"?"":`<p class="note">${esc(msg)}</p>`;
const bs=(S.drift&&S.drift.books)||[];if(S.drBook>=bs.length)S.drBook=0;
$("dr-books").hidden=bs.length<2;$("dr-books").innerHTML=bs.length>1?'<span class="label">Book</span>'+bs.map((b,i)=>`<button class="${i===S.drBook?"on":""}" onclick="S.drBook=${i};renderDrift()">${esc(b.label||b.name)}</button>`).join(" "):"";
$("dr-all").innerHTML=bs.length?"<tr><th class=\"l\">Book</th><th class=\"l\">Status</th><th>Closed</th><th>Mean</th><th>Median</th><th>Win</th><th>Net $</th><th>Equity $</th><th>Open</th><th class=\"l\">Last activity (UTC)</th></tr>"+bs.map(b=>{const a=(b.stats||{}).ALL||{};
return`<tr><td class="l book">${esc(b.label||b.name)} <span class="muted">${esc(b.dir)}</span></td><td class="l">${drRun(b)}${b.killed?' <span class="tag sm warn">kill switch</span>':""}</td><td>${a.n||0}</td><td class="${cls(a.mean_pct)}">${sgn(a.mean_pct,2)}</td><td class="${cls(a.median_pct)}">${sgn(a.median_pct,2)}</td><td>${a.n?fmt(a.win_pct,0,"%"):"-"}</td><td class="${cls(a.net)}">${a.n?sgn(a.net,2,""):"-"}</td><td>${b.exists?fmt(b.nav_usd,0):"-"}</td><td>${b.exists?(b.open||[]).length:"-"}</td><td class="l mono">${b.last_ts?when(b.last_ts):"-"}</td></tr>`}).join(""):'<tr><td class="muted">No books.</td></tr>';
const b=bs[S.drBook];if(!b||!b.exists){["dr-stats","dr-venues","dr-chart","dr-watch","dr-open","dr-closed","dr-skips","dr-cfg"].forEach(i=>$(i).innerHTML="");if(b)$("dr-stats").innerHTML=`<p class="note">${esc(b.label||b.name)}: no trades log yet in ${esc(b.dir)} (book not started).</p>`;return}
const a=(b.stats||{}).ALL||{},c=b.cfg||{},ret=b.start_usd?(b.nav_usd/b.start_usd-1)*100:null;
tiles("dr-stats",[["Paper equity",fmt(b.nav_usd,0),`$ · started ${fmt(b.start_usd,0)} $`,true],["Return",`<span class="${cls(ret)}">${sgn(ret,2)}</span>`,`${a.n?sgn(a.net,2," $"):"no closed trades"}`],
["Closed trades",fmt(a.n||0,0),a.n?`mean ${sgn(a.mean_pct,2)} · median ${sgn(a.median_pct,2)} · win ${fmt(a.win_pct,0,"%")}`:""],["Open",fmt((b.open||[]).length,0),`${b.settlements_seen||0} settlements seen`],
["Status",b.running?"running":"stopped",`${b.mode}${b.killed?" · kill switch":""} · since ${b.started_ts?when(b.started_ts).slice(0,11):"-"}${b.restarts?` · ${b.restarts} restarts`:""}`]]);
$("dr-vh").textContent=`${b.label||b.name}: by venue`;
$("dr-cfg").textContent=c.mode==="fade"?`Fade: open the fade side ${c.flip_s}s after the settlement, close at +${(c.exit_s||0)/60} min${c.side&&c.side!=="both"?`, ${c.side} only`:""}; |f| ≥ ${c.thr}%, up to $${fmt(c.max_notional,0)} per trade, ${c.lev}x, stop ${c.stop_pct}%. Paper equity $${fmt(c.start_eq,0)} per venue.`
:`BOTH: take the funding-receiving side ${(c.lead_s||0)/60} min before the settlement, flip at +${c.flip_s}s, close at +${(c.exit_s||0)/60} min; |f| ≥ ${c.thr}%, up to $${fmt(c.max_notional,0)} per trade, ${c.lev}x, stop ${c.stop_pct}%. Paper equity $${fmt(c.start_eq,0)} per venue.`;
const pe=Object.entries(b.periods||{});if(pe.length)$("dr-cfg").textContent+=" Complete history (oldest first): "+pe.map(([k,x])=>`${k} ${x.n||0} trades${x.n?`, ${sgn(x.net,2," $")}, mean ${sgn(x.mean_pct,2)}, win ${fmt(x.win_pct,0,"%")}`:""}`).join(" · ")+". 'recorder backfill' = the live recorder's book reads before this book existed (not paper fills, no stop).";
const vs=Object.keys(b.eq||{});$("dr-venues").innerHTML="<tr><th class=\"l\">Venue</th><th>Equity $</th><th>Closed</th><th>Mean</th><th>Median</th><th>Win</th><th>Net $</th><th>Funding paid $</th><th>Funding predicted $</th><th>Run leg $</th><th>Fade leg $</th><th>Fees $</th></tr>"+
[...vs,"ALL"].map(v=>{const x=(b.stats||{})[v]||{n:0};return`<tr><td class="l book">${v==="ALL"?"All":esc(v)}</td><td>${fmt(v==="ALL"?b.nav_usd:b.eq[v],0)}</td><td>${x.n}</td><td class="${cls(x.mean_pct)}">${x.n?sgn(x.mean_pct,2):"-"}</td><td class="${cls(x.median_pct)}">${x.n?sgn(x.median_pct,2):"-"}</td><td>${x.n?fmt(x.win_pct,0,"%"):"-"}</td><td class="${cls(x.net)}">${x.n?sgn(x.net,2,""):"-"}</td><td>${x.n?fmt(x.funding,2):"-"}</td><td class="muted">${x.n&&x.funding_pred!=null?fmt(x.funding_pred,2)+(x.paid_known!=null?` (${x.paid_known}/${x.n} paid)`:""):"-"}</td><td>${x.n?sgn(x.run,2,""):"-"}</td><td>${x.n?sgn(x.fade,2,""):"-"}</td><td>${x.n?fmt(x.fees,2):"-"}</td></tr>`}).join("");
chart("dr-chart",[{name:"Equity",pts:[[b.started_ts||0,b.start_usd],...(b.equity||[])],ret}],b.start_usd);
const w=b.watching||[],wa=b.watch_age_s,t0=now()-(wa||0),inm=x=>{const m=Math.round((x-t0)/60);return m>=60?`${Math.floor(m/60)} h ${m%60} m`:`${m} m`};
$("dr-wsub").textContent=wa==null?"No watch list yet: the book runs older code (restart it on the 12-09 trader).":`Next settlements up to 8 h out, soonest first, with coins down to half the bar (list ${fmt(wa,0)} s old${wa>120?": the book may not be running":""}). Funding is the venue's current predicted rate and can still move before the settlement; 'under bar' is skipped unless it rises. Depth is read live within 1 h of the settlement: walk = price paid beyond mid for $1k in and the $2k flip; max = largest size inside the ${fmt(c.slip_cap,2)}% slippage cap.`;
$("dr-watch").innerHTML=w.length?"<tr><th class=\"l\">Settlement (UTC)</th><th>In</th><th class=\"l\">Venue</th><th class=\"l\">Contract</th><th>Funding</th><th>Bar</th><th class=\"l\">Side</th><th class=\"l\">Enters (UTC)</th><th class=\"l\">Status</th><th>$1k walk</th><th>$2k flip walk</th><th>Max size $</th></tr>"+w.map(r=>`<tr${r.clears===false?' class="muted"':""}><td class="l mono">${when(r.T)}</td><td>${inm(r.T)}</td><td class="l">${esc(r.v)}</td><td class="l book">${esc(r.sym)}</td><td>${sgn(r.f*100,3)}</td><td>${r.thr==null?"-":fmt(r.thr,2,"%")}</td><td class="l">${drSide(r.side)}</td><td class="l mono">${when(r.enter_at)}</td><td class="l"><span class="tag sm ${r.status==="ahead"||r.status==="waiting"?"lime":r.status.startsWith("open")?"warn":""}">${esc(r.status)}</span></td><td>${r.walk_1k==null?"-":fmt(r.walk_1k,3,"%")}</td><td>${r.flip_walk_2k==null?"-":fmt(r.flip_walk_2k,3,"%")}</td><td>${r.cap_usd==null?"-":fmt(r.cap_usd,0)}</td></tr>`).join(""):'<tr><td class="muted">No settlement within 8 h has funding near the bar.</td></tr>';
const t=now();$("dr-open").innerHTML=(b.open||[]).length?"<tr><th class=\"l\">Venue</th><th class=\"l\">Contract</th><th class=\"l\">Leg</th><th class=\"l\">Side</th><th>Funding</th><th>Size $</th><th>Entry</th><th>Stop</th><th class=\"l\">Settlement (UTC)</th></tr>"+b.open.map(p=>`<tr><td class="l">${esc(p.v)}</td><td class="l book">${esc(p.sym)}</td><td class="l">${esc(p.leg)}</td><td class="l">${drSide(p.side)}</td><td>${sgn(p.f*100,3)}</td><td>${fmt(p.usd,0)}</td><td>${fmt(p.px,5)}</td><td>${fmt(p.stop,5)}</td><td class="l mono">${when(p.T)}</td></tr>`).join(""):'<tr><td class="muted">Nothing open.</td></tr>';
const hp=pe.length>0;$("dr-closed").innerHTML=(b.closes||[]).length?"<tr>"+(hp?"<th class=\"l\">Period</th>":"")+"<th class=\"l\">Closed (UTC)</th><th class=\"l\">Venue</th><th class=\"l\">Contract</th><th>Funding pred</th><th>Funding paid</th><th class=\"l\">Side</th><th>Size $</th><th>Net $</th><th>Net</th><th>Funding $</th><th>Run $</th><th>Fade $</th><th>Fees $</th><th>Late ms</th><th class=\"l\">Exit</th></tr>"+
b.closes.map(r=>`<tr>${hp?`<td class="l"><span class="tag sm ${r.period==="recorder backfill"?"warn":""}">${esc(r.period||"")}</span></td>`:""}<td class="l mono">${when(r.t)}</td><td class="l">${esc(r.v)}</td><td class="l book">${esc(r.sym)}</td><td>${r.f==null?"-":sgn(r.f*100,3)}</td><td>${c.mode==="fade"?"-":r.f_paid==null?'<span class="muted">pending</span>':sgn(r.f_paid*100,3)}</td><td class="l">${drSide(r.side)}</td><td>${fmt(r.usd,0)}</td><td class="${cls(r.net)}">${sgn(r.net,2,"")}</td><td class="${cls(r.ret_pct)}">${sgn(r.ret_pct,2)}</td><td>${fmt(r.funding,2)}${r.funding_pred!=null&&Math.abs(r.funding_pred-r.funding)>0.005?` <span class="muted">(pred ${fmt(r.funding_pred,2)})</span>`:""}</td><td>${r.run_pnl==null?"-":sgn(r.run_pnl,2,"")}</td><td>${r.fade_pnl==null?"-":sgn(r.fade_pnl,2,"")}</td><td>${fmt(r.fees,2)}</td><td>${r.late_ms==null?"-":fmt(r.late_ms,0)}</td><td class="l">${esc(r.why||"")}</td></tr>`).join(""):'<tr><td class="muted">No closed trades yet.</td></tr>';
const sk=Object.entries(b.skips||{});$("dr-skips").innerHTML=sk.length?"<tr><th class=\"l\">Reason</th><th>Count</th></tr>"+sk.map(([k,v])=>`<tr><td class="l">${esc(k)}</td><td>${v}</td></tr>`).join("")+`<tr><td class="l muted">errors / stops</td><td>${b.errors||0} / ${b.stops||0}</td></tr>`:'<tr><td class="muted">No skips.</td></tr>'}
/* 12-16 MZFq IPO short paper book (mzfq-ipo feed) */
function ipoState(){if(!S.ipoEnabled)return["off","Not connected: set TB_IPO_FEED_URL on the Supermeme app."];
if(!S.ipo||!S.ipo.rows)return["wait",S.ipo&&S.ipo.error?`IPO feed unreachable: ${S.ipo.error}`:"Waiting for the IPO book's first update."];
if(S.ipo.stale)return["stale",`Showing the last update from ${when(S.ipo.fetched_ts||S.ipo.built_ts)} UTC: the IPO feed is unreachable (${S.ipo.error||"no answer"}).`];
if(S.ipo.sync_age_s!=null&&S.ipo.sync_age_s>30*3600)return["old",`Last sync ${fmt(S.ipo.sync_age_s/3600,0)} h ago: the daily sync may have stopped.`];return["ok",""]}
const ipoBor=b=>{if(!b)return'<span class="muted">no read</span>';if(!b.listed)return'<span class="tag sm warn">not in IBKR file</span>';
return`${b.fee==null?"-":fmt(b.fee,2,"%")} · ${b.avail==null?"-":fmt(b.avail,0)}${b.plus?"+":""}`};
const ipoP=v=>v==null?"-":`<span class="${cls(v)}">${sgn(v)}</span>`;
function renderIpo(){const[st,msg]=ipoState();$("ipo-note").innerHTML=st==="ok"?"":`<p class="note">${esc(msg)}</p>`;
const I=S.ipo||{},rows=I.rows||[],M=I.meta||{},C=(I.closed_forward||{}),o=rows.filter(r=>r.state==="open"),u=rows.filter(r=>r.state==="upcoming"),c=rows.filter(r=>r.state==="closed");
const cb=C.net_b5||{n:0},ch=C.hedged_b5||{n:0},bt=(I.rule||{}).backtest_mean_pct;
tiles("ipo-stats",[["Open shorts",fmt(o.length,0),`$${fmt(I.open_notional||0,0)} short · $${fmt(I.open_notional||0,0)} QQQ long`,true],
["Open P&amp;L, b5",`<span class="${cls(I.open_pnl_b5_usd)}">${sgn(I.open_pnl_b5_usd,0,"")}</span>`,`$ · hedged ${sgn(I.open_pnl_hedged_b5_usd,0," $")}`],
["Closed (forward)",fmt(cb.n||0,0),cb.n?`mean ${sgn(cb.mean)} · median ${sgn(cb.median)} · win ${fmt(cb.win,0,"%")}`:`backtest +${bt}%/trade`],
["Closed hedged",ch.n?`<span class="${cls(ch.mean)}">${sgn(ch.mean)}</span>`:"-",ch.n?`mean per trade, n ${ch.n}`:"none yet"],
["Upcoming",fmt(u.length,0),u.length?`next entry ~${u[0].est_entry} (${esc(u[0].t)})`:""],
["Last sync",M.last_sync?M.last_sync.slice(5,16).replace("T"," "):"-",`UTC · IBKR ${M.last_ibkr?fmt(M.last_ibkr_n,0)+" symbols":"FAILED"}`]]);
$("ipo-open").innerHTML=o.length?'<tr><th class="l">Ticker</th><th class="l">Name</th><th>Deal $M</th><th class="l">Entry</th><th>Entry px</th><th class="l">Mark</th><th>Mark px</th><th>Size $</th><th>Net b0</th><th>Net b5</th><th>Net real</th><th>QQQ leg</th><th>Hedged b5</th><th>Hedged real</th><th>P&amp;L b5 $</th><th>Max up</th><th class="l">IBKR at entry</th><th class="l">IBKR now (fee · shares)</th><th class="l">Exit ~</th></tr>'+
o.map(r=>`<tr><td class="l book">${esc(r.t)}${r.pre_start?" *":""}</td><td class="l">${esc((r.name||"").slice(0,26))}</td><td>${fmt(r.usd_m,0)}</td><td class="l mono">${r.entry_date}</td><td>${fmt(r.entry_px,2)}</td><td class="l mono">${r.mark_date||"-"}</td><td>${fmt(r.mark_px,2)}</td><td>${fmt(r.notional,0)}${r.adv_capped?' <span class="tag sm">ADV cap</span>':""}</td><td>${ipoP(r.net_b0)}</td><td>${ipoP(r.net_b5)}</td><td>${ipoP(r.net_real)}</td><td>${ipoP(r.qqq_ret)}</td><td>${ipoP(r.hedged_b5)}</td><td>${ipoP(r.hedged_real)}</td><td class="${cls(r.pnl_b5_usd)}">${sgn(r.pnl_b5_usd,0,"")}</td><td>${r.max_up_pct==null?"-":sgn(r.max_up_pct,0)}${r.liq?' <span class="tag sm neg">2x</span>':r.stop50_hit?' <span class="tag sm warn">+50%</span>':""}</td><td class="l">${ipoBor(r.entry_borrow)}</td><td class="l">${ipoBor(r.borrow_now||r.borrow_last)}</td><td class="l mono">${r.est_exit||"-"}</td></tr>`).join(""):'<tr><td class="muted">No open shorts.</td></tr>';
$("ipo-up").innerHTML=u.length?'<tr><th class="l">Ticker</th><th class="l">Name</th><th class="l">IPO</th><th>Deal $M</th><th>Bars so far</th><th class="l">Entry ~</th><th class="l">Exit ~</th><th class="l">IBKR now (fee · shares)</th></tr>'+
u.map(r=>`<tr><td class="l book">${esc(r.t)}</td><td class="l">${esc((r.name||"").slice(0,30))}</td><td class="l mono">${r.ipo}</td><td>${fmt(r.usd_m,0)}</td><td>${r.bars||0} / 63</td><td class="l mono">${r.est_entry||"-"}</td><td class="l mono">${r.est_exit||"-"}</td><td class="l">${ipoBor(r.borrow_now)}</td></tr>`).join(""):'<tr><td class="muted">No IPO in the pipeline.</td></tr>';
$("ipo-csub").textContent=`Forward closes only in the totals ('*' = entered before the book started). Backtest: ${(I.rule||{}).backtest_note||""}.`;
$("ipo-closed").innerHTML=c.length?'<tr><th class="l">Ticker</th><th class="l">Entry</th><th>Entry px</th><th class="l">Exit</th><th>Exit px</th><th>Size $</th><th>Net b0</th><th>Net b5</th><th>Net real</th><th>Avg fee</th><th>QQQ leg</th><th>Hedged b5</th><th>Hedged real</th><th>P&amp;L b5 $</th><th>Hedged $</th></tr>'+
c.map(r=>`<tr><td class="l book">${esc(r.t)}${r.pre_start?" *":""}</td><td class="l mono">${r.entry_date}</td><td>${fmt(r.entry_px,2)}</td><td class="l mono">${r.exit_date}</td><td>${fmt(r.exit_px,2)}</td><td>${fmt(r.notional,0)}</td><td>${ipoP(r.net_b0)}</td><td>${ipoP(r.net_b5)}</td><td>${ipoP(r.net_real)}</td><td>${r.fee_avg==null?"-":fmt(r.fee_avg,2,"%")}</td><td>${ipoP(r.qqq_ret)}</td><td>${ipoP(r.hedged_b5)}</td><td>${ipoP(r.hedged_real)}</td><td class="${cls(r.pnl_b5_usd)}">${sgn(r.pnl_b5_usd,0,"")}</td><td class="${cls(r.pnl_hedged_b5_usd)}">${sgn(r.pnl_hedged_b5_usd,0,"")}</td></tr>`).join(""):'<tr><td class="muted">No closed shorts yet.</td></tr>';
$("ipo-log").innerHTML=(I.log||[]).length?I.log.slice().reverse().map(l=>`<tr><td class="l mono">${esc(l)}</td></tr>`).join(""):'<tr><td class="muted">No syncs yet.</td></tr>'}
/* 12-17 Hetzner box graduation ride sniper (boxgrad.feed) */
/* 12-18 live card: box gradlive.py snapshot (~1 s): open trades, watched curves, completions */
function spk(v,w,h){v=(v||[]).filter(x=>x!=null);if(v.length<2)return"";const lo=Math.min(...v),hi=Math.max(...v),r=hi-lo||1;
const pts=v.map((y,i)=>(i*w/(v.length-1)).toFixed(1)+","+(h-1-(y-lo)*(h-2)/r).toFixed(1)).join(" ");
return`<svg class="gl-spark" width="${w}" height="${h}" viewBox="0 0 ${w} ${h}" aria-hidden="true"><polyline fill="none" style="stroke:var(--${v[v.length-1]>=v[0]?"pos":"neg"});stroke-width:1.5" points="${pts}"/></svg>`}
function glLinks(m){return m?`<span class="gl-lk"><a href="https://pump.fun/coin/${esc(m)}" target="_blank" rel="noopener">pump</a><a href="https://dexscreener.com/solana/${esc(m)}" target="_blank" rel="noopener">dex</a><a href="https://solscan.io/token/${esc(m)}" target="_blank" rel="noopener">scan</a></span>`:""}
function glTok(r){return`<b>${esc(r.symbol||"?")}</b> <span class="muted">${esc((r.name||"").slice(0,18))}</span><br><span class="mono muted">${esc((r.mint||r.curve||"").slice(0,8))}</span> ${glLinks(r.mint)}`}
/* 12-23 Block button (Jerome: block a coin I don't want the sniper to enter). Shown BLOCKED only when the box's sync
   lists it in a fresh grad_arm heartbeat (what the sniper has in memory); else pending / on file / box not answering. */
function glBlkSt(curve,mint){const B=(S.gradlive||{}).blocks;if(!B)return{st:"nobox"};
const k=(B.keys||{})[curve]||(mint&&(B.keys||{})[mint]);
const rq=(B.requests||[]).find(q=>q.curve===curve&&/pending|running/.test(q.state));
const F=B.file||{},onfile=Object.entries(F).some(([kk,e])=>kk===curve||kk===mint||(e&&(e.alt===curve||(mint&&e.alt===mint))));
if(rq)return{st:"pend",act:rq.action,B};if(!B.box_ok)return{st:"nobox",B,k,onfile};if(k)return{st:"blocked",key:k,B};
if(onfile)return{st:"file",B};return{st:"open",B}}
function glBlk(r){if(!r||!r.curve)return"";const x=glBlkSt(r.curve,r.mint),a=`'${esc(r.curve)}','${esc(r.mint||"")}','${esc(r.symbol||"")}'`,bs="padding:2px 8px;margin-top:3px;font:inherit;font-size:11px;cursor:pointer;border:1px solid var(--neg,#b00);background:var(--surface)";
if(x.st==="pend")return`<span class="muted" style="font-size:11px">${x.act==="unblock"?"Unblocking":"Blocking"}… waiting for the box</span>`;
if(x.st==="nobox")return`<button disabled style="${bs};opacity:.5" title="${x.B?"box sync "+(x.B.sync_age_s==null?"never seen":x.B.sync_age_s+" s old"):"no box sync yet"}: start or restart gradclose.py on the box">${x.k||x.onfile?"BLOCKED? box not answering":"Block: box not answering"}</button>`;
if(x.st==="blocked")return`<b class="neg" style="font-size:11px">BLOCKED</b> <button onclick="glBlock(${a},'unblock')" style="${bs};color:inherit;border-color:var(--line,#999)">Unblock</button>`;
if(x.st==="file")return`<span class="neg" style="font-size:11px" title="on the box block file, but the running grad_arm has not confirmed it (not restarted with grad_blocks.py, or not running)">on file, sniper not confirming</span> <button onclick="glBlock(${a},'unblock')" style="${bs};color:inherit;border-color:var(--line,#999)">Unblock</button>`;
return`<button onclick="glBlock(${a},'block')" style="${bs};color:var(--neg,#b00)" title="the sniper skips every buy on this coin (ride + bundle tester); an open bag still sells">Block</button>`}
function glBlock(curve,mint,sym,act){const nm=sym||(mint||curve).slice(0,8);
if(act==="block"&&!confirm(`Block ${nm}? The sniper will not buy it (ride or bundle tester) until you unblock it. An open bag still sells as normal.`))return;
const n=$("bg-closemsg");n.textContent=(act==="block"?"Blocking ":"Unblocking ")+nm+"…";fetch("api/boxgrad/block",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({curve,mint:mint||null,sym:sym||null,action:act})}).then(r=>r.json().then(d=>({ok:r.ok,d}))).then(({ok,d})=>{n.innerHTML=ok?esc(d.msg||"queued"):`<span class="neg">${esc(d.error||"refused")}</span>`;if(ok&&S.gradlive){const B=S.gradlive.blocks=S.gradlive.blocks||{};B.requests=[{id:d.id,curve,action:act,state:"pending"}].concat(B.requests||[]);renderGradLive()}}).catch(e=>{n.innerHTML=`<span class="neg">Could not reach the block endpoint: ${esc(String(e))}</span>`})}
function glBlockList(){const B=(S.gradlive||{}).blocks;if(!B)return"";const L=B.loaded||{},F=B.file||{},ks=[...new Set(Object.keys(L).concat(Object.keys(F)))];
const head=`<p class="label eyebrow" style="margin-top:10px">Blocked coins</p><p class="sub">${B.box_ok?`box sync ${fmt(B.sync_age_s,0)} s ago`:`<span class="neg">box not answering (${B.sync_age_s==null?"never seen":"last sync "+agoStr(Math.round(B.sync_age_s))+" ago"}): start gradclose.py on the box</span>`} · sniper ${B.arm_ok?`confirms the list (heartbeat ${fmt(B.arm_age_s,0)} s, pid ${esc(String(B.arm_pid||"?"))})`:`<span class="neg">not confirming${B.arm_age_s!=null?" (heartbeat "+agoStr(Math.round(B.arm_age_s))+" old)":" (no heartbeat: grad_arm without grad_blocks.py, or stopped)"}</span>`}${B.arm_err?` · <span class="neg">${esc(String(B.arm_err).slice(0,160))}</span>`:""}</p>`;
const rows=ks.map(k=>{const e=L[k]||F[k]||{},ok=!!L[k],mint=e.alt&&k!==e.alt?e.alt:"";return`<tr><td class="l"><b>${esc(e.sym||"?")}</b> <span class="mono muted">${esc(k.slice(0,8))}</span>${e.alt?` <span class="mono muted">/ ${esc(e.alt.slice(0,8))}</span>`:""}</td><td class="l ${ok?"neg":""}">${ok?"BLOCKED (sniper confirmed)":"on file, not confirmed"}</td><td class="l">${esc(e.by||"")}</td><td class="l mono">${e.t?when(e.t):"-"}</td><td><button onclick="glBlock('${esc(k)}','${esc(mint)}','${esc(e.sym||"")}','unblock')" ${B.box_ok?"":"disabled"} style="padding:2px 8px;font:inherit;font-size:11px;cursor:pointer">Unblock</button></td></tr>`}).join("");
const R=(B.requests||[]).slice(0,5).map(q=>`<tr><td class="l mono">${when(q.t)}</td><td class="l">${esc(q.action)} ${esc(q.sym||"")} <span class="mono muted">${esc((q.curve||"").slice(0,8))}</span></td><td class="l ${q.state==="done"?"pos":/failed|expired|refused/.test(q.state)?"neg":""}">${esc(q.state)}</td><td class="l">${esc(q.msg||"")}</td></tr>`).join("");
return head+(rows?`<div class="scroll"><table><tr><th class="l">Coin</th><th class="l">State</th><th class="l">By</th><th class="l">Since (UTC)</th><th></th></tr>${rows}</table></div>`:'<p class="muted">No coin blocked. Use Block on a curve in the watching table (or on the box: python3 grad_blocks.py block ADDRESS).</p>')+(R?`<div class="scroll"><table><tr><th class="l">Asked (UTC)</th><th class="l">Request</th><th class="l">State</th><th class="l">Detail</th></tr>${R}</table></div>`:"")}
function glSniper(c){const b=((S.boxgrad||{}).by_curve||{})[c];if(!b)return'<span class="muted">-</span>';
return(b.fired.length?`<b>${esc(b.fired.join("+"))}</b>`:"")+(b.trade_net_sol!=null?` <span class="${cls(b.trade_net_sol)}">${sgn(b.trade_net_sol,4,"")}</span>`:"")+(b.measured?` <span class="muted" title="passed every ride gate; ride is measure only (GRAD_RIDE_FIRE=0), so no buy was sent">measured</span>`:"")+(b.skip?` <span class="muted" title="${esc(b.skip)}">skip: ${esc(glGateTxt(b.gate)||b.skip.slice(0,28))}</span>`:"")+(b.gate_skips>1?` <span class="muted">(${b.gate_skips}x)</span>`:"")}
function glGateTxt(g){if(!g)return"";if(g.unknown!=null)return`${g.gate} not known yet`;const p=g.gate!=="rts";return`${g.gate} ${fmt(p?100*g.val:g.val,p?1:3,p?"%":"")} ${g.op} ${fmt(p?100*g.lim:g.lim,p?0:2,p?"%":"")}`}
/* 12-20 watching table: columns chosen + ordered by the viewer (Jerome), saved in this browser (localStorage gl_cols) */
const glW=x=>x?`<span class="pos">${x.buys}</span>/<span class="neg">${x.sells}</span>`:"-",glV=x=>x?`<span class="pos">${fmt(x.buy_sol,2)}</span>/<span class="neg">${fmt(x.sell_sol,2)}</span>`:"-",glP=x=>x&&x.chg_pct!=null?`<span class="${cls(x.chg_pct)}">${sgn(x.chg_pct,1)}</span>`:"-";
/* 12-29 (Jerome): live rts / top 10 / top 1 from the sniper's saved history + grey out coins that fail the bar now */
function glFail(r,g){const b=r.bar;return!!(b&&(b.fails||[]).some(f=>f.gate===g))}
const glRts=r=>{if(r.rts!=null)return`<span class="${glFail(r,"rts")?"neg":""}" title="round-trip share from grad_arm's saved history (${esc(r.rts_state||"")}, ${r.rts_wallets??"?"} wallets, ${r.rts_trades??"?"} trades, last read ${r.rts_age_s==null?"?":fmt(r.rts_age_s,0)+" s"} ago${r.rts_fresh?"":", not tail-fresh: the sniper may still be catching up"})">${glFail(r,"rts")?"<b>":""}${fmt(r.rts,3)}${glFail(r,"rts")?"</b>":""}</span>${r.rts_fresh?"":' <span class="muted" style="font-size:10px">old</span>'}`;
return r.rts_state?`<span class="muted gl-pend" title="${esc(r.rts_err||"")}">${esc(r.rts_state==="hist"?"loading":r.rts_state)}</span>`:'<span class="muted" title="no saved history: more than the rts start SOL left, or not watched by grad_arm">-</span>'};
const glHf=(r,k,g)=>r[k]==null?(r.rts_state&&r.rts_state!=="ready"?'<span class="muted gl-pend">…</span>':"-"):`<span class="${glFail(r,g)?"neg":""}">${glFail(r,g)?"<b>":""}${fmt(100*r[k],1,"%")}${glFail(r,g)?"</b>":""}</span>`;
const glBal=()=>(((S.gradlive||{}).cfg||{}).holders_mode)==="bal";
function glBarCell(r){const b=r.bar;if(!b)return"-";if(b.fails&&b.fails.length)return'<span class="neg">'+b.fails.map(f=>`${esc(f.gate)} ${fmt(f.gate==="rts"?f.val:100*f.val,f.gate==="rts"?3:1,f.gate==="rts"?"":"%")} ${f.gate==="top10"?"≥":">"} ${fmt(f.gate==="rts"?f.lim:100*f.lim,f.gate==="rts"?2:0,f.gate==="rts"?"":"%")}`).join(", ")+"</span>";
return b.pending&&b.pending.length?`<span class="muted gl-pend">${esc(b.pending.join(", "))} not known yet</span>`:'<span class="pos">passes</span>'}
const GL_COLS=[
["token","Token",1,r=>glTok(r)+"<br>"+glBlk(r)],
["status","Status",1,r=>esc(r.status),r=>/fire/.test(r.status)?"pos":/skip/.test(r.status)?"muted":""],
["sol_left","SOL left",0,r=>`<b>${fmt(r.sol_left,3)}</b>`],
["progress","Progress",1,r=>`<span class="gl-bar"><i style="width:${Math.min(100,Math.max(0,r.progress_pct))}%"></i></span>${fmt(r.progress_pct,1)}%`],
["real_sol","Real SOL",0,r=>fmt(r.real_sol,2)],
["at_done","At done",0,r=>fmt(r.sol_at_completion,1)],
["mcap","MCap",0,r=>r.mcap_usd!=null?"$"+fmt(r.mcap_usd/1000,1)+"k":fmt(r.mcap_sol,0)+" SOL"],
["chg1","1m",0,r=>glP(r.m1)],["chg5","5m",0,r=>glP(r.m5)],
["tx1","Txns 1m",0,r=>glW(r.m1)],["vol1","Vol 1m",0,r=>glV(r.m1)],
["tx5","Txns 5m",0,r=>glW(r.m5)],["vol5","Vol 5m",0,r=>glV(r.m5)],
["last","Last trade",0,r=>r.last_trade_s==null?"-":fmt(r.last_trade_s,0)+" s"],
["holders","Holders",0,r=>r.holders??"-"],
["bar","Bar",1,r=>glBarCell(r),r=>"gl-why"],
["rts","RTS",0,r=>glRts(r)],
["top1","Top 1",0,r=>r.top1_pct==null?"-":(glBal()&&glFail(r,"top1")?`<b class="neg">${fmt(r.top1_pct,1,"%")}</b>`:fmt(r.top1_pct,1,"%"))],
["top10","Top 10",0,r=>r.top10_pct==null?"-":(glBal()&&glFail(r,"top10")?`<b class="neg">${fmt(r.top10_pct,1,"%")}</b>`:fmt(r.top10_pct,1,"%"))],
["htop10","Top 10 hist",0,r=>glBal()?glHf(r,"rts_top10","_"):glHf(r,"rts_top10","top10")],
["htop1","Top 1 hist",0,r=>glBal()?glHf(r,"rts_top1","_"):glHf(r,"rts_top1","top1")],
["dev","Dev",0,r=>r.dev_pct==null?"-":fmt(r.dev_pct,1,"%")],
["flags","Flags",1,r=>esc((r.flags||[]).join(" "))||"-"],
["sniper","Sniper",1,r=>glSniper(r.curve)],
["spark","Real SOL 10 min",1,r=>spk(r.spark,110,24)]];
const GL_BY=Object.fromEntries(GL_COLS.map(c=>[c[0],c]));
function glColCfg(){let a=[];try{a=JSON.parse(localStorage.getItem("gl_cols")||"[]")}catch(e){a=[]}
a=(Array.isArray(a)?a:[]).filter(x=>x&&GL_BY[x.k]);const seen=new Set(a.map(x=>x.k));
GL_COLS.forEach(c=>{if(!seen.has(c[0]))a.push({k:c[0],on:true})});return a}
function glColSave(a){try{localStorage.setItem("gl_cols",JSON.stringify(a))}catch(e){}glColPanel();if(S.gradlive)glCurves(S.gradlive.curves||[])}
function glColDo(op,k){let a=glColCfg();const i=a.findIndex(x=>x.k===k);
if(op==="reset"){try{localStorage.removeItem("gl_cols")}catch(e){}a=glColCfg()}
else if(op==="all"||op==="none")a.forEach(x=>x.on=op==="all"||x.k==="token");
else if(i<0)return;else if(op==="tog")a[i].on=!a[i].on;
else if(op==="up"&&i>0)[a[i-1],a[i]]=[a[i],a[i-1]];
else if(op==="down"&&i<a.length-1)[a[i+1],a[i]]=[a[i],a[i+1]];
else if(op==="top")a.unshift(a.splice(i,1)[0]);
glColSave(a)}
function glColMove(from,to){glDragT=0;const a=glColCfg(),i=a.findIndex(x=>x.k===from),j=a.findIndex(x=>x.k===to);if(i<0||j<0||i===j)return;a.splice(j,0,a.splice(i,1)[0]);glColSave(a)}
function glColToggle(){const p=$("bg-colpanel");if(!p)return;p.hidden=!p.hidden;if(!p.hidden)glColPanel()}
function glColPanel(){const p=$("bg-colpanel");if(!p||p.hidden)return;const a=glColCfg(),n=a.filter(x=>x.on).length;
p.innerHTML=`<p class="muted" style="margin:0 0 6px;font-size:12px">${n} of ${a.length} shown. Tick to show or hide, use the arrows (or drag a row, or drag a column header in the table) to change the order. Saved in this browser.</p>
<div style="margin-bottom:6px"><button class="gl-cb" onclick="glColDo('all')">Show all</button><button class="gl-cb" onclick="glColDo('none')">Hide all</button><button class="gl-cb" onclick="glColDo('reset')">Reset to default</button></div>`+
a.map((x,i)=>`<div class="gl-crow" draggable="true" data-k="${x.k}" ondragstart="event.dataTransfer.setData('text/plain','${x.k}')" ondragover="event.preventDefault()" ondrop="event.preventDefault();glColMove(event.dataTransfer.getData('text/plain'),'${x.k}')"><span class="gl-grip" aria-hidden="true">⋮⋮</span><label><input type="checkbox" ${x.on?"checked":""} onchange="glColDo('tog','${x.k}')"> ${esc(GL_BY[x.k][1])}</label><span style="margin-left:auto"><button class="gl-cb" title="Move to the front" onclick="glColDo('top','${x.k}')" ${i?"":"disabled"}>⤒</button><button class="gl-cb" title="Move left" onclick="glColDo('up','${x.k}')" ${i?"":"disabled"}>↑</button><button class="gl-cb" title="Move right" onclick="glColDo('down','${x.k}')" ${i<a.length-1?"":"disabled"}>↓</button></span></div>`).join("")}
let glDragT=0;function glDragOn(){glDragT=Date.now()}
function glCurves(C){const t=$("bg-curves");if(!t)return;if(Date.now()-glDragT<15000)return;const cols=glColCfg().filter(x=>x.on).map(x=>GL_BY[x.k]);
if(!cols.length){t.innerHTML='<tr><td class="muted">Every column is hidden: open Columns to pick some.</td></tr>';return}
t.innerHTML=C.length?'<tr>'+cols.map(c=>`<th class="${c[2]?"l":""}" draggable="true" title="Drag onto another header to move this column" ondragstart="glDragOn();event.dataTransfer.setData('text/plain','${c[0]}')" ondragend="glDragT=0;if(S.gradlive)glCurves(S.gradlive.curves||[])" ondragover="event.preventDefault()" ondrop="event.preventDefault();glColMove(event.dataTransfer.getData('text/plain'),'${c[0]}')">${esc(c[1])}</th>`).join("")+'</tr>'+
C.map(r=>'<tr'+(r.bar&&(r.bar.fails||[]).length?' class="gl-fail" title="fails the ride bar now: the sniper would skip it"':"")+'>'+cols.map(c=>{const x=c[4]?c[4](r):"";return`<td class="${(c[2]?"l":"")+(x?" "+x:"")}">${c[3](r)}</td>`}).join("")+'</tr>').join(""):'<tr><td class="muted">No curves in the sniper\'s watch window right now.</td></tr>'}
function glIsCrew(m){return((S.boxgrad&&S.boxgrad.crew&&S.boxgrad.crew.open)||[]).some(c=>c.m8===(m||"").slice(0,8))}
function glOpenCard(o,L,crw){const ph={curve:"on the curve (not complete)",frozen:"curve complete, waiting for the migration (frozen)",pool:"migrated: pool live"}[o.phase]||o.phase;
const cr=(L.closes||[]).find(c=>c.mint===o.mint&&(c.state==="pending"||c.state==="running"));
return`<div class="gl-open"><p class="label eyebrow">Open trade${crw?" · <b>bundle tester</b>":""} · ${esc(ph)}</p><div style="display:flex;gap:10px;align-items:center;flex-wrap:wrap"><div>${glTok(o)}</div><button onclick="glClose('${esc(o.mint)}','${esc(o.symbol||"")}')" ${cr?"disabled":""} style="margin-left:auto;padding:8px 18px;border:2px solid var(--neg,#b00);background:var(--surface);color:var(--neg,#b00);cursor:pointer;font:inherit;font-weight:700">${cr?"Closing… ("+esc(cr.state)+")":"Close: sell now"}</button></div>
<div style="display:flex;gap:18px;align-items:center;flex-wrap:wrap;margin-top:8px"><div class="big ${cls(o.pnl_sol)}">${o.pnl_sol==null?"-":sgn(o.pnl_sol,4," SOL")}</div><div class="big ${cls(o.pnl_pct)}" style="font-size:22px">${o.pnl_pct==null?"":sgn(o.pnl_pct,1)}</div>${spk(o.spark,220,44)}</div>
<div class="gl-kv"><div>Cost<b>${o.cost_sol==null?"reading…":fmt(o.cost_sol,4)}</b></div><div>Value now<b>${o.value_sol==null?"-":fmt(o.value_sol,4)}</b></div><div>Tokens<b>${fmt(o.tokens/1e6,0)}</b></div><div>Since our buy<b>${o.since_buy_s==null?"-":fmt(o.since_buy_s,0)+" s"}</b></div><div>Since pool seen<b>${o.since_pool_s==null?"-":fmt(o.since_pool_s,0)+" s"}</b></div><div>Pool SOL<b>${o.pool_quote_sol==null?"-":fmt(o.pool_quote_sol,2)}${o.boost_sol?` <span class="muted">+${fmt(o.boost_sol,1)} boost</span>`:""}</b></div><div>Pool fee<b>${fmt(o.pool_fee_bps/100,2,"%")}</b><span class="muted">${esc(o.pool_fee_src||"")}</span></div></div>
${(o.trades||[]).length?`<div class="scroll"><table><tr><th class="l">Pool trades (UTC)</th><th class="l">Side</th><th>SOL</th></tr>${o.trades.slice(0,10).map(x=>`<tr><td class="l mono">${when(x.t)}</td><td class="l ${x.side==="buy"?"pos":"neg"}">${x.side}</td><td>${fmt(x.sol,3)}</td></tr>`).join("")}</table></div>`:""}
${(o.log||[]).length?`<pre style="white-space:pre-wrap;word-break:break-word;background:var(--sunken);padding:8px;font:500 11px/1.4 var(--mono);margin:8px 0 0">${esc(o.log.join("\n"))}</pre>`:""}
<p class="muted" style="font-size:12px;margin:6px 0 0">Value = bag sold now: on the curve at its reserves (1.25% fee est), frozen = last curve price, pool = into the pool's reserves + boost at the pool fee shown. Cost = SOL the wallet paid in the tx that opened the token account (rent left out).</p></div>`}
/* 12-21 Jerome: open ride and open tester trades side by side at the top of #/grad */
function glOpenCols(O,L){const B=S.boxgrad||{},rm=(B.ride_mode||{}).mode,E=((B.crew||{}).settings)||{},CO=((B.crew||{}).open)||[];
const R=O.filter(o=>!glIsCrew(o.mint)),T=O.filter(o=>glIsCrew(o.mint)),Tlog=CO.filter(c=>!O.some(o=>(o.mint||"").slice(0,8)===c.m8));
const rs=rm==="measure"?"MEASURE ONLY":rm==="armed"?"ARMED":rm==="dry"?"dry run":rm==="stopped"?"stopped":"-",ts=!Object.keys(E).length?"-":E.GRAD_CREW!=="1"?"off":E.GRAD_CREW_FIRE==="1"?"ARMED":"dry";
const head=(t,st,n)=>`<h3 class="gl-h" style="margin-top:0">${t} <span class="muted" style="font-size:13px;font-weight:600">${esc(st)} · ${n} open</span></h3>`;
$("bg-open").innerHTML=`<div>${head("Ride",rs,R.length)}${R.length?R.map(o=>glOpenCard(o,L,false)).join(""):'<p class="muted">No ride trade open.</p>'}</div>`+
`<div>${head("Bundle tester",ts,T.length+Tlog.length)}${T.map(o=>glOpenCard(o,L,true)).join("")}${Tlog.map(c=>`<div class="gl-open"><p class="label eyebrow">Open trade · <b>bundle tester</b> · ${esc(c.phase)} (from the log; wallet bag not seen yet)</p><div class="mono">${esc(c.m8)}</div><div class="gl-kv"><div>Buy<b>${fmt(c.sol,3)} SOL</b></div><div>Mig slot<b>${c.slot??"-"}</b></div><div>rts<b>${c.rts==null?"-":fmt(c.rts,3)}</b></div><div>top10<b>${c.top10==null?"-":fmt(c.top10,3)}</b></div></div></div>`).join("")}${T.length+Tlog.length?"":'<p class="muted">No tester trade open.</p>'}</div>`}
/* 12-31 completed curves persist: supermeme stores every completion gradlive.py sends (completions.json); the live
   snapshot and the stored list (boxgrad feed) are merged by curve, so the table survives deploys and gradlive.py gaps */
function glComps(){const m=new Map();for(const r of ((S.boxgrad||{}).completions||[]).concat((S.gradlive||{}).completions||[]))if(r&&r.curve)m.set(r.curve,Object.assign(m.get(r.curve)||{},r));
return[...m.values()].sort((a,b)=>(b.t_complete||0)-(a.t_complete||0)).slice(0,300)}
function glCompsOnly(){const P=glComps();$("bg-comps").innerHTML=P.length?'<tr><th class="l">Completed (UTC)</th><th class="l">Token</th><th>Real SOL</th><th class="l">Pool</th><th class="l">Sniper</th></tr>'+P.map(r=>`<tr><td class="l mono">${r.t_complete?when(r.t_complete):"-"}</td><td class="l mono">${esc(r.symbol||"")} ${esc((r.mint||r.curve||"").slice(0,8))} ${glLinks(r.mint)}</td><td>${r.real_sol==null?"-":fmt(r.real_sol,1)}</td><td class="l">${r.t_pool?`after ${fmt(r.lag_s,0)} s`:r.t_gave_up?'<span class="neg">no pool in 15 min</span>':'<span class="muted">waiting…</span>'}</td><td class="l">${glSniper(r.curve)}</td></tr>`).join(""):'<tr><td class="muted">No completions seen yet.</td></tr>'}
function renderGradLive(){const L=S.gradlive;if(!$("bg-live"))return;
if(!L){$("bg-lsub").textContent="Waiting for the box's gradlive.py (start it on the box: it sends this card a snapshot every second).";["bg-closes","bg-curves"].forEach(i=>$(i).innerHTML="");glCompsOnly();$("bg-open").innerHTML='<p class="muted">Waiting for the box\'s gradlive.py: open trades show here once it runs.</p>';return}
const age=Math.max(0,Date.now()/1000-(L.rx||0)),cf=L.cfg||{},sn=L.sniper;
$("bg-lsub").innerHTML=`${age>10?`<span class="neg">updated ${agoStr(Math.round(age))} ago: gradlive.py may be down</span>`:`updated ${fmt(age,0)} s ago`} · ride ${sn?(((S.boxgrad||{}).ride_mode||{}).mode==="measure"?"<b>MEASURE ONLY</b>":sn.fire?"<b>ARMED</b>":"dry"):'<span class="neg">not running</span>'} · fires at ≤ ${fmt(cf.complete_max_sol,2)} SOL left · prepped ≤ ${fmt(cf.prep_sol,1)} · skips curves under ${fmt(cf.min_curve_sol,0)} SOL at completion${cf.rts_start_sol!=null?` · rts ${cf.rts_max>0?"≤ "+fmt(cf.rts_max,2)+" (unknown: "+esc(cf.rts_unknown||"skip")+")":"log only"}, history from ≤ ${fmt(cf.rts_start_sol,1)} SOL left, cap ${fmt(cf.rts_max_credits,0)} credits/curve`:""}${cf.top10_max!=null?` · top 10 ${cf.top10_max>0?"< "+fmt(100*cf.top10_max,0)+"%":"off"} · top 1 ${cf.top1_max>0?"≤ "+fmt(100*cf.top1_max,0)+"%":"off"} (${cf.holders_mode==="bal"?"from balance reads":"from history"}) · greyed rows fail the bar now`:""} · SOL ${L.sol_usd?"$"+fmt(L.sol_usd,2):"-"}${L.sol_usd_age_s>180?` <span class="neg">(stale ${agoStr(Math.round(L.sol_usd_age_s))})</span>`:""}${Object.keys(L.hidden||{}).length?` · <span class="muted">${Object.values(L.hidden).reduce((a,b)=>a+b,0)} watched curve(s) hidden, the sniper won't trade them: ${esc(Object.entries(L.hidden).map(([k,v])=>v+" "+k).join(", "))}</span>`:""}${(L.errors||[]).length?` · <span class="muted">${L.errors.length} read error(s): ${esc(L.errors.join(" | ").slice(0,160))}</span>`:""}`;
const O=L.open||[];glOpenCols(O,L);
const K=L.closes||[];$("bg-closes").innerHTML=K.length?'<p class="label eyebrow" style="margin-top:10px">Close requests</p><div class="scroll"><table><tr><th class="l">Asked (UTC)</th><th class="l">Token</th><th class="l">State</th><th>SOL out</th><th class="l">Detail</th></tr>'+K.map(c=>`<tr><td class="l mono">${when(c.t)}</td><td class="l mono">${esc((c.mint||"").slice(0,8))} ${glLinks(c.mint)}</td><td class="l ${c.state==="done"?"pos":/failed|expired|refused/.test(c.state)?"neg":""}">${esc(c.state)}</td><td>${c.sol_out==null?"-":fmt(c.sol_out,4)}</td><td class="l" style="max-width:420px;white-space:normal;word-break:break-word">${c.sig?`<a href="https://solscan.io/tx/${esc(c.sig)}" target="_blank" rel="noopener">tx</a> `:""}${esc(c.msg||(c.out||"").slice(-300))}</td></tr>`).join("")+'</table></div>':"";
$("bg-closes").innerHTML+=glBlockList();
glCurves(L.curves||[]);
glCompsOnly()}
function glClose(m,sym){const t=prompt(`Sell the WHOLE ${sym||m.slice(0,8)} bag now, at market, from the sniper wallet?\n\nThe box runs the sniper's own sell (grad_arm.py sellbag) once. This can't be undone.\n\nType CLOSE to confirm.`);if(t!=="CLOSE")return;
const n=$("bg-closemsg");n.textContent="Sending…";fetch("api/boxgrad/close",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({mint:m,confirm:t})}).then(r=>r.json().then(d=>({ok:r.ok,d}))).then(({ok,d})=>{n.innerHTML=ok?esc(d.msg||"queued"):`<span class="neg">${esc(d.error||"refused")}</span>`}).catch(e=>{n.innerHTML=`<span class="neg">Could not reach the close endpoint: ${esc(String(e))}</span>`})}
/* 12-21 bundle migration tester (boxgrad.feed crew) */
function renderGradCrew(){const B=S.boxgrad,C=B&&B.crew,ids=["bg-cstats","bg-cpstats","bg-copen","bg-ctrades","bg-cdec","bg-cskips","bg-cpaper","bg-ccoins"];if(!$("bg-crew"))return;
if(!C){$("bg-csub").dataset.x="";ids.forEach(i=>$(i).innerHTML="");$("bg-copen").innerHTML='<p class="muted">Waiting for the first sniper update.</p>';return}
const E=C.settings||{},A=C.stats.all||{},D=C.stats.last_24h||{},P=C.paper_stats||{},on=E.GRAD_CREW==="1",fire=E.GRAD_CREW_FIRE==="1";
const set=[["sol","GRAD_CREW_SOL"," SOL"],["hold","GRAD_CREW_HOLD_S"," s"],["rts ≤","GRAD_CREW_MAX_RTS",""],["top10 <","GRAD_CREW_MAX_TOP10",""],["skip pool in ≥","GRAD_CREW_BIG_SOL"," SOL"],["max lag","GRAD_CREW_MAX_LAG_SLOTS"," slots"],["max trades","GRAD_CREW_MAX_TRADES",""],["max loss","GRAD_CREW_MAX_LOSS_SOL"," SOL"],["rule","GRAD_CREW_RULE",""]].filter(x=>E[x[1]]!=null).map(x=>`${x[0]} ${esc(E[x[1]])}${x[2]}`).join(" · ");
tiles("bg-cstats",[["Tester",!Object.keys(E).length?"-":on?(fire?"ARMED":"dry"):"off",(set||"settings not set on the command line (grad_arm defaults)"),on&&fire],
["Net, all tester trades",`<span class="${cls(A.total_sol)}">${sgn(A.total_sol,4," SOL")}</span>`,`${A.n||0} with a bag ${sgn(A.net_sol,4,"")} · ${A.no_bag||0} no bag ${sgn(A.no_bag_sol,4,"")}`],
["Last 24 h",`<span class="${cls(D.total_sol)}">${sgn(D.total_sol,4," SOL")}</span>`,`${D.n||0} trades · ${fmt(C.decisions_24h,0)} decisions · ${fmt(C.buys_24h,0)} buys`],
["Per trade",A.n?`<span class="${cls(A.mean_pct)}">${sgn(A.mean_pct,1)}</span>`:"-",A.n?`mean · median ${sgn(A.median_pct,1)} · win ${fmt(A.win_pct,0,"%")} · ${sgn(A.mean_sol,4," SOL")} mean`:"no tester trades yet"]]);
tiles("bg-cpstats",[["Paper net",P.n?`<span class="${cls(P.net_sol)}">${sgn(P.net_sol,4," SOL")}</span>`:"-",P.n?`${P.n} paper trades at the tester size`:"no paper rows yet"],["Per paper trade",P.n?`<span class="${cls(P.mean_pct)}">${sgn(P.mean_pct,1)}</span>`:"-",P.n?`mean · median ${sgn(P.median_pct,1)} · win ${fmt(P.win_pct,0,"%")}`:"-"]]);
const L=S.gradlive,LO=(L&&L.open)||[],O=C.open||[];
$("bg-copen").innerHTML=O.length?'<div class="scroll"><table><tr><th class="l">Mint</th><th class="l">Phase</th><th>Buy SOL</th><th>Cost SOL</th><th>Value SOL</th><th>P&amp;L SOL</th><th>P&amp;L %</th><th>Held s</th><th>Mig slot</th><th>Curve buys</th><th>rts</th><th>top10</th><th>Pool in SOL</th><th>Read lag</th><th></th></tr>'+O.map(o=>{const lv=LO.find(x=>(x.mint||"").slice(0,8)===o.m8)||{};
return`<tr><td class="l mono">${lv.mint?glTok(lv):esc(o.m8)}</td><td class="l">${esc(o.phase)}</td><td>${fmt(o.sol,3)}</td><td>${lv.cost_sol==null?"-":fmt(lv.cost_sol,4)}</td><td>${lv.value_sol==null?"-":fmt(lv.value_sol,4)}</td><td class="${cls(lv.pnl_sol)}">${lv.pnl_sol==null?"-":sgn(lv.pnl_sol,4,"")}</td><td class="${cls(lv.pnl_pct)}">${lv.pnl_pct==null?"-":sgn(lv.pnl_pct,1)}</td><td>${lv.since_buy_s==null?"-":fmt(lv.since_buy_s,0)}</td><td class="mono">${o.slot}</td><td>${o.buys_in_slot??"-"}${o.buy_sol_in_slot!=null?` <span class="muted">${fmt(o.buy_sol_in_slot,2)}</span>`:""}</td><td>${o.rts==null?"-":fmt(o.rts,3)}</td><td>${o.top10==null?"-":fmt(o.top10,3)}</td><td>${o.pool_in_sol==null?"-":sgn(o.pool_in_sol,2,"")}</td><td>${o.pool_read_lag??"-"}</td><td>${lv.spark?spk(lv.spark,120,28):""}</td></tr>`}).join("")+'</table></div><p class="sub">From the sniper log (BUY logged, no TRADE line yet); value / P&amp;L from the live wallet bag when gradlive.py sees it. Close with its card in Open trades at the top.</p>':'<p class="muted">No tester trade open.</p>';
const tr=[...(C.trades||[])].reverse(),tk=t=>t.pool?`<a href="https://dexscreener.com/solana/${esc(t.pool)}" target="_blank" rel="noopener">${esc((t.mint||t.curve||"").slice(0,8))}</a>`:esc((t.mint||t.curve||"").slice(0,8));
$("bg-ctrades").innerHTML=tr.length?'<tr><th class="l">Time (UTC)</th><th class="l">Mint</th><th>Net SOL</th><th>Net %</th><th class="l">Exit</th><th>Cost SOL</th><th>Land after mig</th><th>Read lag</th><th>Pool in SOL</th><th>Curve buys</th><th>rts</th><th>top10</th><th>Run SOL</th><th class="l">Notes</th></tr>'+tr.map(t=>`<tr${t.bag?"":' class="muted"'}><td class="l mono">${t.ts?when(t.ts):"-"}</td><td class="l mono">${tk(t)}</td><td class="${cls(t.net_sol)}">${t.net_sol==null?"-":sgn(t.net_sol,4,"")}</td><td class="${cls(t.net_pct)}">${t.net_pct==null||!t.bag?"-":sgn(t.net_pct,1)}</td><td class="l">${t.bag?esc(t.exit||"-"):t.no_land?"not landed":"no bag"}</td><td>${t.cost_sol!=null?fmt(t.cost_sol,4):t.buy_sol==null?"-":fmt(t.buy_sol,3)+"*"}</td><td>${t.land_slots_after_mig??"-"}</td><td>${t.pool_read_lag??"-"}</td><td>${t.pool_in_sol==null?"-":sgn(t.pool_in_sol,2,"")}</td><td>${t.buys_in_slot??"-"}${t.buy_sol_in_slot!=null?` <span class="muted">${fmt(t.buy_sol_in_slot,2)}</span>`:""}</td><td>${t.rts==null?"-":fmt(t.rts,3)}</td><td>${t.top10==null?"-":fmt(t.top10,3)}</td><td class="${cls(t.crew_net_sol)}">${t.crew_net_sol==null?"-":sgn(t.crew_net_sol,4,"")}</td><td class="l">${t.why?`<span class="neg">${esc(t.why)}</span> `:t.landed_err?`<span class="neg">${esc(typeof t.landed_err==="string"?t.landed_err:JSON.stringify(t.landed_err)).slice(0,80)}</span> `:""}${t.bag_left?'<span class="neg">bag left</span> ':""}${t.error?`<span class="neg" title="${esc(t.error)}">error</span> `:""}${(t.ledger_unread||[]).length?`<span class="muted">ledger unread: ${esc(t.ledger_unread.join(","))}</span>`:""}</td></tr>`).join(""):'<tr><td class="muted">No tester trades yet.</td></tr>';
const cm=$("bg-cmulti")&&$("bg-cmulti").checked,CC=(C.coins||[]).filter(c=>!cm||c.n>1).slice(0,40),AC={wait:"muted",skip:"muted",repeat:"muted",error:"neg"};
if($("bg-ccoins"))$("bg-ccoins").innerHTML=CC.length?CC.map(c=>{const nm=esc((c.mint||c.curve||"").slice(0,8)),lk=c.pool?`<a class="mono" href="https://dexscreener.com/solana/${esc(c.pool)}" target="_blank" rel="noopener">${nm}</a>`:`<span class="mono">${nm}</span>`,fc=c.bought?cls(c.net_sol):/^no bag/.test(c.final)?"neg":"muted";
return`<div style="border-top:1px solid var(--line,#8883);padding:8px 0"><div style="display:flex;flex-wrap:wrap;gap:4px 10px;align-items:baseline"><b>${lk}</b><span class="${fc}">${esc(c.final)}</span><span class="muted">${c.n} attempt${c.n===1?"":"s"}${c.net_sol!=null?` · net ${sgn(c.net_sol,4," SOL")}`:""}</span></div><ol style="margin:4px 0 0;padding-left:20px;font-size:13px;line-height:1.45">${c.attempts.map(a=>{const g=[a.rts!=null?"rts "+fmt(a.rts,3):"",a.top10!=null?"top10 "+fmt(a.top10,3):"",a.top1!=null?"top1 "+fmt(a.top1,3):""].filter(Boolean).join(" · ");
return`<li><span class="mono muted">${a.ts?when(a.ts):"-"} · slot ${a.slot??"-"}${a.slots_after_prev!=null?` (+${a.slots_after_prev})`:""}</span> <b>${esc(a.act.toUpperCase())}</b> <span class="${a.act==="buy"?(a.bag?cls(a.net_sol):"neg"):AC[a.act]||""}">${esc(a.res)}</span>${a.waited?` <span class="muted">· ${esc(a.waited)}</span>`:""}${g?` <span class="muted">· ${g}</span>`:""}</li>`}).join("")}</ol></div>`}).join(""):`<p class="muted">No bundle attempts shipped yet${cm?" with 2+ attempts":""}.</p>`;
const nb=$("bg-cnb")&&$("bg-cnb").checked,DA=[...(C.decisions||[])].reverse(),DC=DA.filter(x=>nb||!/^not bundled/.test(x.skip||"")),hid=DA.length-DC.length;
$("bg-cdec").innerHTML=DC.length?'<tr><th class="l">Time (UTC)</th><th class="l">Mint</th><th class="l">Decision</th><th>Mig slot</th><th>Curve buys</th><th>rts</th><th>top10</th><th>Pool in SOL</th><th>Read lag</th><th>Wallet SOL</th><th class="l">Reason</th></tr>'+DC.map(x=>`<tr${x.decision==="skip"?' class="muted"':""}><td class="l mono">${x.ts?when(x.ts):"-"}</td><td class="l mono">${x.pool?`<a href="https://dexscreener.com/solana/${esc(x.pool)}" target="_blank" rel="noopener">${esc((x.mint||x.curve||"").slice(0,8))}</a>`:esc((x.mint||x.curve||"").slice(0,8))}</td><td class="l">${x.decision==="BUY"?`<b>BUY</b>${x.net_sol!=null?` <span class="${cls(x.net_sol)}">${sgn(x.net_sol,4,"")}</span>`:""}`:esc(x.decision)}</td><td class="mono">${x.slot??"-"}</td><td>${x.buys_in_slot??"-"}${x.buy_sol_in_slot!=null?` <span class="muted">${fmt(x.buy_sol_in_slot,2)}</span>`:""}</td><td>${x.rts==null?"-":fmt(x.rts,3)}</td><td>${x.top10==null?"-":fmt(x.top10,3)}</td><td>${x.pool_in_sol==null?"-":sgn(x.pool_in_sol,2,"")}</td><td>${x.pool_read_lag??"-"}</td><td>${x.wallet_sol==null?"-":fmt(x.wallet_sol,3)}</td><td class="l muted">${esc(String(x.skip||x.error||"").slice(0,110))}</td></tr>`).join(""):`<tr><td class="muted">No ${nb?"":"bundled "}migration decisions shipped yet${hid?` (${hid} not-bundled rows hidden)`:""}.</td></tr>`;
$("bg-cskips").innerHTML=(C.skips_24h||[]).length?'<tr><th class="l">Reason</th><th>Count</th></tr>'+C.skips_24h.map(([k,n])=>`<tr><td class="l">${esc(k)}</td><td>${n}</td></tr>`).join(""):'<tr><td class="muted">No skips in the last 24 h.</td></tr>';
const PV=[...(C.paper||[])].reverse();$("bg-cpsub").textContent=P.n?`${P.n} paper rows: the first readable pool state after the migration, sold at the same exit. Net ${sgn(P.net_sol,4," SOL")} at the tester size.`:"Matches the tester saw but did not trade (dry, caps, busy), priced at the same exit.";
$("bg-cpaper").innerHTML=PV.length?'<tr><th class="l">Time (UTC)</th><th class="l">Mint</th><th>Paper %</th><th>Paper SOL</th><th class="l">Exit</th><th>Entry after mig</th><th>Entry pool SOL</th><th class="l">Why not traded</th></tr>'+PV.map(x=>`<tr><td class="l mono">${x.ts?when(x.ts):"-"}</td><td class="l mono">${esc((x.mint||x.curve||"").slice(0,8))}</td><td class="${cls(x.pct)}">${x.pct==null?"-":sgn(x.pct,1)}</td><td class="${cls(x.net_sol)}">${x.net_sol==null?"-":sgn(x.net_sol,4,"")}</td><td class="l">${esc(x.exit||"-")}</td><td>${x.entry_slots_after_mig??"-"}</td><td>${x.entry_quote_sol==null?"-":fmt(x.entry_quote_sol,2)}</td><td class="l muted">${esc(String(x.skip||x.error||"").slice(0,90))}</td></tr>`).join(""):'<tr><td class="muted">No paper rows yet.</td></tr>'}
function glSub(k){if(k)try{localStorage.setItem("gsub",k)}catch(e){}let v="ride";try{v=localStorage.getItem("gsub")||"ride"}catch(e){}if(v!=="bundle")v="ride";
if($("bg-subs"))$("bg-subs").innerHTML='<span class="label">Section</span>'+[["ride","Ride sniper"],["bundle","Bundle trader"]].map(([x,l])=>`<button class="${x===v?"on":""}" onclick="glSub('${x}')">${l}</button>`).join(" ");
if($("bg-ride-sec"))$("bg-ride-sec").hidden=v!=="ride";if($("bg-crew-sec"))$("bg-crew-sec").hidden=v!=="bundle"}
function renderBoxgrad(){glSub();renderGradLive();renderGradCrew();const B=S.boxgrad,ids=["bg-stats","bg-trades","bg-msum","bg-marks","bg-htot","bg-htot-c","bg-hold","bg-days","bg-skips","bg-events","bg-log"];
if(!B){$("bg-note").innerHTML='<p class="note">Waiting for the first sniper update.</p>';ids.forEach(i=>$(i).innerHTML="");return}
const age=B.age_s==null?null:B.age_s+Math.max(0,Date.now()/1000-(S.boxgradAt||Date.now()/1000)),st=B.status||{},procs=st.procs||[];
$("bg-note").innerHTML=!B.enabled?'<p class="note">Box ingest is off: set the TB_BOXDIP_TOKEN secret on the Supermeme app.</p>':B.last_seen==null?'<p class="note">Nothing received from the box yet: start gradship.py on the box.</p>':age>60?`<p class="note">Last heard from the box ${agoStr(Math.round(age))} ago (${when(B.last_seen)} UTC): the shipper may be down; the sniper itself may still be running.</p>`:"";
const pr=procs[0]||{},env=pr.env||{},armed=procs.some(p=>/--fire/.test(p.cmd||"")&&(p.env||{}).CONFIRM==="1"),rm=(B.ride_mode||{}).mode,W=st.wallet,A=B.stats.all||{},D=B.stats.last_24h||{},ex=A.exits||{};
const set=["GRAD_MODES","GRAD_RIDE_HOLD_S","GRAD_RIDE_WAIT_S","GRAD_COMPLETE_MAX_SOL","GRAD_MAX_TRADES","GRAD_MAX_LOSS_SOL"].filter(k=>env[k]!=null).map(k=>`${k.replace("GRAD_","").toLowerCase()} ${esc(env[k])}`).join(" · ");
tiles("bg-stats",[["Ride",st._rx==null?"-":procs.length?(rm==="measure"?"MEASURE ONLY":armed?"ARMED":"dry run"):"stopped",st._rx==null?"no status yet":procs.length?(rm==="measure"?`no ride buys are sent (GRAD_RIDE_FIRE=0); ${fmt(B.measured_24h||0,0)} ride trigger(s) measured in 24 h; bundle tester state in its own section · `:"")+(set||"running")+` · shipper ${age==null?"-":agoStr(Math.round(age))} ago`:"no grad_arm.py run on the box",armed&&rm!=="measure"],
["Wallet balance",W&&W.sol!=null?fmt(W.sol,4," SOL"):"-",W?`on-chain ${esc((W.addr||"").slice(0,6))}..${esc((W.addr||"").slice(-4))}${W.ts?` · read ${agoStr(Math.round(Date.now()/1000-W.ts))} ago`:" · not read yet"}`:"start gradship.py with --wallet to show it"],
["Net, all trades",`<span class="${cls(A.total_sol)}">${sgn(A.total_sol,4," SOL")}</span>`,`${A.n||0} with a bag ${sgn(A.net_sol,4,"")} · ${A.no_bag||0} no bag ${sgn(A.no_bag_sol,4,"")}`],
["Last 24 h",`<span class="${cls(D.total_sol)}">${sgn(D.total_sol,4," SOL")}</span>`,`${D.n||0} trades · win ${D.win_pct==null?"-":fmt(D.win_pct,0,"%")} · ${fmt(B.triggers_24h,0)} triggers`],
["Per trade",A.n?`<span class="${cls(A.mean_sol)}">${sgn(A.mean_sol,4," SOL")}</span>`:"-",A.n?`mean · median ${sgn(A.median_sol,4,"")} · win ${fmt(A.win_pct,0,"%")} · best ${sgn(A.best_sol,4,"")} / worst ${sgn(A.worst_sol,4,"")}`:"no trades yet"],
["Exits",A.n?Object.keys(ex).length:"-",Object.entries(ex).map(([k,v])=>`${esc(k)} ${v}`).join(" · ")+(A.bag_left?` · <span class="neg">${A.bag_left} bag left</span>`:"")+(A.errors?` · <span class="neg">${A.errors} errors</span>`:"")]]);
const tr=[...(B.trades||[])].reverse(),ds=[...new Set(tr.flatMap(t=>(t.hold_after||[]).map(x=>x.d)))].sort((a,b)=>a-b);
const tk=t=>esc((t.mint||t.curve||"").slice(0,8)),link=t=>t.pool?`<a href="https://dexscreener.com/solana/${esc(t.pool)}" target="_blank" rel="noopener">${tk(t)}</a>`:tk(t);
$("bg-trades").innerHTML=tr.length?'<tr><th class="l">Time (UTC)</th><th class="l">Mint</th><th>Net SOL</th><th>Net %</th><th class="l">Exit</th><th>Cost SOL</th><th>Mig s</th><th>Hold s</th><th>After mig</th><th>Big buy</th><th class="l">Sold by</th>'+ds.map(d=>`<th>+${d}s</th>`).join("")+'</tr>'+tr.map(t=>{const h={};(t.hold_after||[]).forEach(x=>h[x.d]=x);
return`<tr${t.bag?"":' class="muted"'}><td class="l mono">${t.ts?when(t.ts):"-"}</td><td class="l mono">${link(t)}</td><td class="${cls(t.net_sol)}">${t.net_sol==null?(t.wallet_note?`<span class="muted" title="${esc(t.wallet_note)}">top-up</span>`:"-"):sgn(t.net_sol,4,"")}</td><td class="${cls(t.net_pct)}">${t.net_pct==null||!t.bag?"-":sgn(t.net_pct,1)}</td><td class="l">${t.bag?esc(t.exit||"-"):t.no_land?"not landed":"no bag"}${!t.bag&&t.why?` <span class="neg" style="white-space:normal">${esc(t.why)}</span>`:""}${t.bag_left?' <span class="neg">bag left</span>':""}${t.error?` <span class="neg" title="${esc(t.error)}">error</span>`:""}</td><td title="max allowed ${t.buy_sol==null?"-":fmt(t.buy_sol,3)} SOL">${t.cost_sol!=null?fmt(t.cost_sol,3):t.buy_sol==null?"-":fmt(t.buy_sol,3)+"*"}</td><td>${t.mig_s==null?"-":fmt(t.mig_s,1)}</td><td>${t.hold_s==null?"-":fmt(t.hold_s,0)}</td><td>${t.sell_after_mig_slots??"-"}</td><td>${t.big_buy_sol?fmt(t.big_buy_sol,1):"-"}</td><td class="l">${esc(t.sold_by||"-")}</td>`+ds.map(d=>{const x=h[d];return`<td class="${cls(x&&x.pct)}">${x&&x.pct!=null?sgn(x.pct,1):"-"}</td>`}).join("")+"</tr>"}).join(""):'<tr><td class="muted">No trades shipped yet.</td></tr>';
const MS=A.marks||[];$("bg-msum").innerHTML=MS.length?'<tr><th>Sell at</th><th>n</th><th>Net SOL</th><th>As sold SOL</th><th>Mean</th><th>Median</th><th>Win</th></tr>'+MS.map(x=>`<tr><td>+${x.s} s</td><td>${x.n}</td><td class="${cls(x.net_sol)}">${sgn(x.net_sol,4,"")}</td><td class="${cls(x.net_sold_sol)}">${sgn(x.net_sold_sol,4,"")}</td><td class="${cls(x.mean_pct)}">${x.mean_pct==null?"-":sgn(x.mean_pct,1)}</td><td class="${cls(x.median_pct)}">${x.median_pct==null?"-":sgn(x.median_pct,1)}</td><td>${fmt(x.win_pct,0,"%")}</td></tr>`).join(""):'<tr><td class="muted">No migration marks yet (box gradmarks.py writes them a few seconds after each pool sell).</td></tr>';
const MT=(B.trades||[]).filter(t=>t.marks||t.marks_error).slice().reverse(),MSS=[...new Set(MT.flatMap(t=>(t.marks||[]).map(x=>x.s)))].sort((a,b)=>a-b);
$("bg-marks").innerHTML=MT.length?'<tr><th class="l">Time (UTC)</th><th class="l">Mint</th>'+MSS.map(s=>`<th>+${s}s</th>`).join("")+'<th>Our sell</th></tr>'+MT.map(t=>{const m={};(t.marks||[]).forEach(x=>m[x.s]=x);const ms=t.marks_sell||{};const c=x=>x&&x.net_sol!=null?`<td class="${cls(x.net_sol)}">${sgn(x.net_sol,4,"")}${x.pct!=null?`<br><span class="muted">${sgn(x.pct,1)}</span>`:""}</td>`:`<td class="muted"${x&&x.err?` title="${esc(x.err)}"`:""}>${x&&x.err?"?":"-"}</td>`;
return t.marks_error?`<tr><td class="l mono">${t.ts?when(t.ts):"-"}</td><td class="l mono">${link(t)}</td><td class="l muted" colspan="${MSS.length+1}">${esc(t.marks_error)}</td></tr>`:`<tr><td class="l mono">${t.ts?when(t.ts):"-"}</td><td class="l mono">${link(t)}</td>`+MSS.map(s=>c(m[s])).join("")+`<td class="${cls(ms.net_sol)}"><b>${ms.net_sol==null?"-":sgn(ms.net_sol,4,"")}</b><br><span class="muted">+${ms.s??"?"}s${ms.pct!=null?" "+sgn(ms.pct,1):""}</span></td></tr>`}).join(""):'<tr><td class="muted">-</td></tr>';
const HT=A.hold_total||{},htr=(x,miss)=>`<tr><td>${x.s} s</td><td>${x.n} / ${x.of}</td><td>${x.exact}</td><td>${x.interp}</td><td class="${cls(x.mean_pct)}">${sgn(x.mean_pct,1)}</td><td class="${cls(x.median_pct)}">${sgn(x.median_pct,1)}</td><td>${fmt(x.win_pct,0,"%")}</td><td class="${cls(x.net_sol)}">${sgn(x.net_sol,4,"")}</td><td class="${cls(x.net_stop_sol)}">${sgn(x.net_stop_sol,4,"")}</td><td>${x.stopped}</td><td class="${cls(x.net_sold_sol)}">${sgn(x.net_sold_sol,4,"")}</td>${miss?`<td class="muted">${(x.missing||[]).map(m=>esc(m[0])+" "+m[1]).join(", ")||"-"}</td>`:""}</tr>`,hth=miss=>'<tr><th>Hold</th><th>n</th><th>Exact</th><th>Interp</th><th>Mean</th><th>Median</th><th>Win</th><th>Net if held SOL</th><th>With SL 30 SOL</th><th>Stopped</th><th>Net as sold SOL</th>'+(miss?'<th>Not covered</th>':'')+'</tr>';
$("bg-htot").innerHTML=(HT.rows||[]).length?hth(1)+HT.rows.map(x=>htr(x,1)).join(""):'<tr><td class="muted">No marks rows yet (box gradmarks.py prices each pool-sold trade once).</td></tr>';
$("bg-htot-c-h").textContent=HT.common_n?`Same trades at every one of ${(HT.common_holds||[]).join(" / ")} s: ${HT.common_n} of ${HT.trades} trades.`:(HT.trades?`No trade is covered at all of ${(HT.common_holds||[]).join(" / ")} s yet.`:"");
$("bg-htot-c").innerHTML=(HT.common||[]).length?hth(0)+HT.common.map(x=>htr(x,0)).join(""):"";
const HA=A.hold_after||[];$("bg-hold").innerHTML=HA.length?'<tr><th>Delay</th><th>n</th><th>Mean</th><th>Median</th><th>Up</th><th>Net if held SOL</th><th>Net as sold SOL</th></tr>'+HA.map(x=>`<tr><td>+${x.d} s</td><td>${x.n}</td><td class="${cls(x.mean_pct)}">${sgn(x.mean_pct,1)}</td><td class="${cls(x.median_pct)}">${sgn(x.median_pct,1)}</td><td>${fmt(x.up_pct,0,"%")}</td><td class="${cls(x.net_if_held_sol)}">${sgn(x.net_if_held_sol,4,"")}</td><td class="${cls(x.net_sold_sol)}">${sgn(x.net_sold_sol,4,"")}</td></tr>`).join(""):'<tr><td class="muted">No hold-after rows yet (written ~5 min after each pool sell).</td></tr>';
const DY=[...(B.days||[])].reverse();$("bg-days").innerHTML=DY.length?'<tr><th class="l">Day</th><th>Trades</th><th>No bag</th><th>Net SOL</th><th>Mean SOL</th><th>Win</th></tr>'+DY.map(x=>`<tr><td class="l mono">${esc(x.day)}</td><td>${x.n}</td><td>${x.no_bag}</td><td class="${cls(x.total_sol)}">${sgn(x.total_sol,4,"")}</td><td class="${cls(x.mean_sol)}">${x.mean_sol==null?"-":sgn(x.mean_sol,4,"")}</td><td>${x.win_pct==null?"-":fmt(x.win_pct,0,"%")}</td></tr>`).join(""):'<tr><td class="muted">No trades yet.</td></tr>';
$("bg-ssub").textContent=`${fmt(B.triggers_24h,0)} triggers in the last 24 h; the reasons the sniper gave for not trading.${B.measured_24h?` ${fmt(B.measured_24h,0)} ride trigger(s) passed every gate and were only measured (ride is measure only), so they are not counted here as misses.`:""}`;
$("bg-skips").innerHTML=(B.skips_24h||[]).length?'<tr><th class="l">Reason</th><th>Count</th></tr>'+B.skips_24h.map(([k,n])=>`<tr><td class="l">${esc(k)}</td><td>${n}</td></tr>`).join(""):'<tr><td class="muted">No skips in the last 24 h.</td></tr>';
{const M=B.ride_misses||{},T=M.table||[],tot=M.n||0,t24=M.n_24h||0,pc=(n,d)=>d?` <span class="muted">${fmt(100*n/d,0)}%</span>`:"";
$("bg-msub").innerHTML=`${tot} completed curve(s) since ${M.since?when(M.since):"-"} (the oldest sniper row held), ${t24} in the last 24 h.${M.migs_on?"":' <span class="neg">No migration feed yet (gradship ships grad-events.jsonl after its restart): only curves gradlive.py watched are counted.</span>'}${M.gl_window?"":' <span class="muted">gradlive.py does not log the SOL left before completion yet (restart it with the 12-31 copy), so window misses show as "watched, no trigger".</span>'}${(M.excluded||[]).length?` <span class="muted">Left out: ${esc(M.excluded.map(([k,n])=>n+" "+k).join(", "))}.</span>`:""}`;
$("bg-miss").innerHTML=T.length?'<tr><th class="l">Reason</th><th>24 h</th><th>All held</th></tr>'+T.map(x=>`<tr><td class="l">${/^(bought|fired)/.test(x.reason)?"<b>"+esc(x.reason)+"</b>":esc(x.reason)}</td><td>${x.n_24h}${pc(x.n_24h,t24)}</td><td>${x.n}${pc(x.n,tot)}</td></tr>`).join(""):'<tr><td class="muted">No completed curves yet.</td></tr>';
const MR=M.rows||[];$("bg-missrows").innerHTML=MR.length?'<tr><th class="l">Completed (UTC)</th><th class="l">Coin</th><th>SOL left at last read</th><th>Cap</th><th class="l">Reason</th><th class="l">Detail</th></tr>'+MR.map(x=>`<tr><td class="l mono">${x.t?when(x.t):"-"}</td><td class="l mono">${esc(x.symbol||"")} ${esc((x.mint||"").slice(0,8))} ${glLinks(x.mint)}</td><td>${x.left_before_sol==null?"-":fmt(x.left_before_sol,2)}</td><td>${x.cap_sol==null?"-":fmt(x.cap_sol,2)}</td><td class="l">${esc(x.reason)}</td><td class="l muted">${esc(x.detail||"")}${x.skips>1?` (${x.skips} skips)`:""}</td></tr>`).join(""):'<tr><td class="muted">-</td></tr>'}
const GS=B.gate_skips||[];$("bg-gates").innerHTML=GS.length?'<tr><th class="l">Time (UTC)</th><th class="l">Coin</th><th class="l">Gate</th><th>Value</th><th>Limit</th><th>SOL left</th><th class="l">Trigger</th></tr>'+GS.map(g=>{const p=g.gate!=="rts",u=g.unknown!=null;return`<tr><td class="l mono">${g.ts?when(g.ts):"-"}</td><td class="l mono">${esc((g.mint||g.curve||"").slice(0,8))}</td><td class="l">${esc(g.gate)}</td><td class="${u?"muted":"neg"}">${u?"not known yet":fmt(p?100*g.val:g.val,p?1:3,p?"%":"")}</td><td>${u?`<span class="muted">${esc(g.unknown||"")}</span>`:esc(g.op)+" "+fmt(p?100*g.lim:g.lim,p?0:2,p?"%":"")}</td><td>${g.rem_sol==null?"-":fmt(g.rem_sol,3)}</td><td class="l">${esc(g.trigger||"")}</td></tr>`}).join(""):'<tr><td class="muted">No rts / top holder skips in the last 24 h.</td></tr>';
const EV=[...(B.events||[])].reverse();$("bg-events").innerHTML=EV.length?'<tr><th class="l">Time (UTC)</th><th class="l">Kind</th><th class="l">Mode</th><th class="l">Mint</th><th>SOL left</th><th class="l">Skip / error</th></tr>'+EV.map(e=>`<tr><td class="l mono">${e.ts?when(e.ts):"-"}</td><td class="l">${esc((e.kind||"").replace("garm_","").replace("garm","trigger"))}</td><td class="l">${esc([e.mode,e.trigger].filter(Boolean).join(" / "))}</td><td class="l mono">${esc((e.mint||e.curve||"").slice(0,8))}</td><td>${e.rem_sol==null?"-":fmt(e.rem_sol,3)}</td><td class="l muted">${esc(String(e.skip||e.error||"").slice(0,90))}</td></tr>`).join(""):'<tr><td class="muted">No triggers shipped yet.</td></tr>';
const lg=$("bg-log"),atEnd=lg.scrollTop+lg.clientHeight>=lg.scrollHeight-8;lg.textContent=(B.log||[]).join("\n")||"(no log yet)";if(atEnd)lg.scrollTop=lg.scrollHeight}
/* 12-11 Hetzner box dip runner (boxdip.feed) */
function renderBoxdip(){const B=S.boxdip;
if(!B){$("bd-note").innerHTML='<p class="note">Waiting for the first box dip update.</p>';["bd-stats","bd-groups","bd-cap","bd-runs","bd-trades","bd-fires","bd-log"].forEach(i=>$(i).innerHTML="");return}
const age=B.age_s==null?null:B.age_s+Math.max(0,Date.now()/1000-(S.boxdipAt||Date.now()/1000)),st=B.status||{},procs=st.procs||[];
$("bd-note").innerHTML=!B.enabled?'<p class="note">Box ingest is off: set the TB_BOXDIP_TOKEN secret on the Supermeme app.</p>':B.last_seen==null?'<p class="note">Nothing received from the box yet: start dipship.py on the box.</p>':age>60?`<p class="note">Last heard from the box ${agoStr(Math.round(age))} ago (${when(B.last_seen)} UTC): the shipper may be down; the runner itself may still be running.</p>`:"";
const C=B.capital||{},W=st.wallet,armed=procs.some(c=>/--fire/.test(c)),run=procs.length>0,a=B.stats.all||{},b=B.stats.busy||{},d=B.stats.last_24h||{},T=B.trade_stats||{};
tiles("bd-stats",[["Runner",st._rx==null?"-":run?(armed?"ARMED":"measure"):"stopped",st._rx==null?"no status yet":run?`${procs.length} process${procs.length>1?"es":""} · shipper ${age==null?"-":agoStr(Math.round(age))} ago`:"no run_localshred.py on the box",armed],
["Fires",fmt(B.n_fires,0),`${fmt(B.fires_24h,0)} in the last 24 h`],
["Busy fires, mid net",b.n?sgn(b.mean_pct,2):"-",b.n?`mean · median ${sgn(b.median_pct,2)} · win ${fmt(b.win_pct,0,"%")} · n ${b.n}`:"no results yet"],
["Real trades",fmt(T.landed||0,0),`landed, all ${T.runs||0} run${T.runs===1?"":"s"} · ${T.dropped||0} dropped${T.missing_rows?` · <span class="neg">${T.missing_rows} with no log row</span>`:""}`],
["Wallet balance",W&&W.sol!=null?fmt(W.sol,4," SOL"):"-",W?`on-chain ${esc((W.addr||"").slice(0,6))}..${esc((W.addr||"").slice(-4))}${W.ts?` · read ${agoStr(Math.round(Date.now()/1000-W.ts))} ago`:" · not read yet"}`:"start dipship.py with --wallet to show it"],
["Trade results (sum)",`<span class="${cls(T.wallet_sol)}">${sgn(T.wallet_sol,4," SOL")}</span>`,"wallet change over each landed trade; leaves out dropped-buy fees, transfers and anything sold after the trade's read"],
["Capital in",C.rows&&C.rows.length?fmt(C.in_sol,4," SOL"):"-",C.rows&&C.rows.length?`opening + deposits - withdrawals${C.in_usd!=null?` · $${fmt(C.in_usd,0)} recorded`:""} · ${C.rows.length} row${C.rows.length>1?"s":""}`:"no capital rows yet (dipcapital.py on the box)"],
["Book P&L vs capital",C.pnl_sol==null?"-":`<span class="${cls(C.pnl_sol)}">${sgn(C.pnl_sol,4," SOL")}</span>`,"wallet balance - capital in: every cost counted, deposits never count as profit"]]);
$("bd-cap").innerHTML=C.rows&&C.rows.length?'<tr><th class="l">Time (UTC)</th><th class="l">Kind</th><th>SOL</th><th>USD</th><th class="l">From / note</th><th class="l">Tx</th></tr>'+C.rows.map(r=>`<tr><td class="l mono">${r.ts?when(r.ts):"-"}</td><td class="l">${esc(r.kind||"")}</td><td class="${r.kind==="withdraw"?"neg":""}">${r.kind==="withdraw"?"-":""}${fmt(r.sol,4,"")}</td><td>${r.usd==null?"-":"$"+fmt(r.usd,2)}</td><td class="l">${esc([r.src,r.note].filter(Boolean).join(" · "))}</td><td class="l mono">${r.sig?`<a href="https://solscan.io/tx/${esc(r.sig)}" target="_blank" rel="noopener">${esc(r.sig.slice(0,10))}...</a>`:"-"}</td></tr>`).join(""):'<tr><td class="muted">No capital rows yet.</td></tr>';
const RN=B.runs||[];$("bd-tsub").dataset.runs=RN.length;
const grow=(l,x)=>`<tr><td class="l">${l}</td><td>${x.n||0}</td><td class="${cls(x.mean_pct)}">${x.n?sgn(x.mean_pct,2):"-"}</td><td class="${cls(x.median_pct)}">${x.n?sgn(x.median_pct,2):"-"}</td><td>${x.n?fmt(x.win_pct,0,"%"):"-"}</td><td>${x.n?x.traps:"-"}</td></tr>`;
$("bd-groups").innerHTML="<tr><th class=\"l\">Group</th><th>n</th><th>Mean</th><th>Median</th><th>Win</th><th>Traps</th></tr>"+grow("All fires with a result",a)+grow("Busy (trade filter)",b)+grow("All, last 24 h",d);
const rrow=(l,r,sol,when)=>{const h=r.holds||{},hk=Object.keys(h).sort();return`<tr><td class="l">${l}</td><td class="l mono">${when}</td><td>${r.n||0}${r.dropped?` <span class="muted">+${r.dropped} dropped</span>`:""}</td><td class="${cls(r.mean_pct)}">${r.n?sgn(r.mean_pct,2):"-"}</td><td class="${cls(r.median_pct)}">${r.n?sgn(r.median_pct,2):"-"}</td><td>${r.n?fmt(r.win_pct,0,"%"):"-"}</td><td class="${cls(sol)}">${sgn(sol,4,"")}</td><td>${r.n?`${sgn(r.best_pct,1)} / ${sgn(r.worst_pct,1)}`:"-"}</td><td class="${r.pulls?"neg":""}">${r.pull_known?r.pulls:"-"}</td><td>${r.pull_pct==null?"-":fmt(r.pull_pct,0,"%")}${r.pull_known&&r.pull_known<r.n?` <span class="muted">of ${r.pull_known}</span>`:""}</td><td>${r.pull_known?(r.dodged||0):"-"}</td><td class="${cls(r.mean_ex_trap_pct)}">${r.mean_ex_trap_pct==null?"-":sgn(r.mean_ex_trap_pct,2)}${r.n_ex_trap!=null&&r.n_ex_trap<r.n?` <span class="muted">n ${r.n_ex_trap}</span>`:""}</td><td>${r.land_n==null?"-":"N+"+fmt(r.land_n,2)}</td><td>${r.land_n1_pct==null?"-":fmt(r.land_n1_pct,0,"%")}</td><td>${r.send_land==null?"-":fmt(r.send_land,2)}</td><td>${r.hold_mean==null?"-":fmt(r.hold_mean,2)}</td><td class="l mono">${hk.length?hk.map(k=>`h${k}×${h[k]}`).join(" "):"-"}</td><td>${r.size_sol==null?"-":fmt(r.size_sol,3)}</td><td>${r.slip_used_bps==null?"-":fmt(r.slip_used_bps,0)}</td></tr>`};
const RA=B.run_all||{},span=r=>r.first_ts?`${when(r.first_ts)} → ${when(r.last_ts)}`:"-";
$("bd-runs").innerHTML=RN.length?'<tr><th class="l">Run</th><th class="l">From → to (UTC)</th><th>Trades</th><th>Mean</th><th>Median</th><th>Win</th><th>SOL</th><th>Best / worst</th><th>Trapped</th><th>Trap %</th><th>Dodged</th><th>Mean ex-traps</th><th>Avg land</th><th>N+1 %</th><th>Send→land</th><th>Avg hold</th><th class="l">Hold mix</th><th>Avg size SOL</th><th>Slip used bps</th></tr>'+[...RN].reverse().map(r=>rrow("Run "+r.run,r,r.wallet_sol,span(r))).join("")+(RN.length>1?rrow("<b>All runs</b>",{...RA,dropped:T.dropped},T.wallet_sol,""):""):'<tr><td class="muted">No real trades shipped yet.</td></tr>';
const tr=[...(B.trades||[])].reverse();$("bd-tsub").textContent=tr.length?"Newest first, every run in the trades log (Run 1 = oldest; # = the trade number the runner logs, restarting each run). Net = the executor's true net on the trade's size; wallet = SOL change of the box wallet over the trade. By run: "+RN.map(r=>`run ${r.run} ${r.landed} landed${r.dropped?` + ${r.dropped} dropped`:""} ${sgn(r.wallet_sol,4," SOL")}`).join(" · "):"";
$("bd-trades").innerHTML=tr.length?"<tr><th class=\"l\">Time (UTC)</th><th>Run</th><th>#</th><th class=\"l\">Pool</th><th class=\"l\">Result</th><th>Net</th><th>Wallet SOL</th><th>Run SOL</th><th>Slip used</th><th>Land slots</th><th>Hold slots</th><th class=\"l\">Send</th></tr>"+tr.map(t=>`<tr${t.landed?"":' class="muted"'}><td class="l mono">${t.ts?when(t.ts):"-"}</td><td>${t.run_no??"-"}</td><td>${t.landed?(t.n_trades??"-"):"-"}</td><td class="l mono" title="${esc(t.pool)}">${esc((t.pool||"").slice(0,8))}</td><td class="l">${t.landed?"landed":`dropped${t.why?` <span class="muted">${esc(String(t.why).slice(0,60))}</span>`:""}`}</td><td class="${cls(t.true_net)}">${t.true_net==null?"-":sgn(100*t.true_net,2)}</td><td class="${cls(t.bal_delta_lam)}">${t.bal_delta_lam==null?"-":sgn(t.bal_delta_lam/1e9,5,"")}</td><td class="${cls(t.net_sol_run)}">${t.net_sol_run==null?"-":sgn(t.net_sol_run,4,"")}</td><td>${t.slip_used==null?"-":fmt(1e4*t.slip_used,0," bps")}</td><td>${t.land_slots??"-"}</td><td>${t.hold_slots??"-"}</td><td class="l">${esc(t.send||"")}</td></tr>`).join(""):'<tr><td class="muted">No real trades shipped yet.</td></tr>';
const fs=[...(B.fires||[])].reverse(),hs=[1,2,3];
$("bd-fires").innerHTML=fs.length?"<tr><th class=\"l\">≈ Time (UTC)</th><th class=\"l\">Pool</th><th>Drop</th><th>Pool SOL</th><th>Size SOL</th><th>act10</th><th>Age s</th><th class=\"l\">Traded?</th>"+hs.map(h=>`<th>Hold ${h}</th>`).join("")+"<th>Mid net</th><th class=\"l\">Trap</th></tr>"+fs.map(f=>`<tr${f.busy?"":' class="muted"'}><td class="l mono">${f.t?when(f.t):"-"}</td><td class="l mono" title="${esc(f.pool)}">${esc((f.pool||"").slice(0,8))}</td><td>${sgn(100*f.move,1)}</td><td>${fmt(f.sol,1)}</td><td>${fmt(f.size_sol,4)}</td><td>${f.act10??"-"}</td><td>${f.age_s==null?"-":fmt(f.age_s,0)}</td><td class="l">${f.busy?"busy":esc(f.skip_why||(f.trade_ok?"quiet":"no"))}</td>`+hs.map(h=>{const v=(f.net_h||{})["net_h"+h];return`<td class="${cls(v)}">${v==null?"-":sgn(100*v,2)}</td>`}).join("")+`<td class="${cls(f.mid_net)}">${f.mid_net==null?'<span class="muted">pending</span>':sgn(100*f.mid_net,2)}${f.hold?` <span class="muted">h${f.hold}</span>`:""}</td><td class="l">${f.trap?'<span class="neg">pull</span>':""}</td></tr>`).join(""):'<tr><td class="muted">No fires shipped yet.</td></tr>';
const lg=$("bd-log"),atEnd=lg.scrollTop+lg.clientHeight>=lg.scrollHeight-8;lg.textContent=(B.log||[]).join("\n")||"(no log yet)";if(atEnd)lg.scrollTop=lg.scrollHeight}
function shortBooks(){const x=(S.shorts&&S.shorts.extra_books)||{};return[["main","Main book (live-mirrored)"],...Object.keys(x).map(k=>[k,k.toUpperCase()+" paper book"])]}
function renderShorts(){const bs=shortBooks();if(!bs.some(b=>b[0]===S.shBook))S.shBook="main";
$("sh-books").hidden=bs.length<2;$("sh-books").innerHTML=bs.length>1?'<span class="label">Book</span>'+bs.map(([k,l])=>`<button class="${k===S.shBook?"on":""}" onclick="S.shBook='${k}';renderShorts()">${esc(l)}</button>`).join(" "):"";
if(S.shBook==="main")return renderShortsOne();const keep=S.shorts;S.shorts={...S.shorts.extra_books[S.shBook]};try{renderShortsOne()}finally{S.shorts=keep}}
function renderShortsOne(){const[st,msg]=shortsState();$("sh-note").innerHTML=st==="ok"?"":`<p class="note">${esc(msg)}</p>`;const f=S.shorts,sh=shortStats();
if(!sh){["sh-stats","sh-groups","sh-chart","sh-open","sh-closed","sh-listings"].forEach(i=>$(i).innerHTML="");return}
renderShortMarket();renderShortLev();
const strat=(f.strategies||[])[0]||{groups:{}};$("sh-strat").textContent=strat.name||"Strategy";$("sh-about").textContent=strat.about||"";
tiles("sh-stats",[["Net asset value",fmt(sh.nav,0),`$ · started ${fmt(f.start_usd,0)} $`,true],["Return",`<span class="${cls(sh.ret)}">${sgn(sh.ret,2)}</span>`,`${sgn(sh.pnl,0," $")}`],
["Open shorts",fmt(sh.open,0),`${fmt(sh.exposure,0)} $ short · ${fmt(sh.pending,0)} listings pending`],["Closed shorts",fmt(sh.closed,0),`mean ${sgn(sh.mean)} per trade`],
["Max drawdown",fmt(sh.dd==null?null:-sh.dd,1,"%"),f.started_ts?`running since ${when(f.started_ts).slice(0,11)}`:""]]);
$("sh-groups").innerHTML="<tr><th>Group</th><th>Open</th><th>Closed</th><th>Mean</th><th>Research</th><th>Win</th><th>P&amp;L $</th></tr>"+
Object.entries(strat.groups||{}).map(([g,v])=>`<tr><td class="book">${esc(g)}</td><td>${v.open}</td><td>${v.closed}</td><td class="${cls(v.mean_pct)}">${sgn(v.mean_pct)}</td><td>${sgn(v.research_pct)}</td><td>${fmt(v.win_pct,0,"%")}</td><td class="${cls(v.pnl_usd)}">${sgn(v.pnl_usd,0,"")}</td></tr>`).join("");
chart("sh-chart",[{name:"NAV",pts:f.equity||[],ret:sh.ret}],f.start_usd);
const head="<tr><th>Opened (UTC)</th><th class=\"l\">Token</th><th class=\"l\">Group</th><th class=\"l\">Venue</th><th>Size $</th><th>Entry</th><th>Price</th><th>Move</th><th>Funding $</th><th>P&amp;L $</th><th>P&amp;L</th><th>",
row=(p,last)=>`<tr><td class="mono">${when(p.entry_ts)}</td><td class="l book">${esc(p.base)}</td><td class="l">${esc(p.group)}</td><td class="l">${esc(p.venue)}</td><td>${fmt(p.size_usd,0)}</td><td>${fmt(p.entry_px,4)}</td><td>${fmt(p.px,4)}</td><td class="${cls(p.price_pct)}">${sgn(p.price_pct)}</td><td class="${cls(p.funding_usd)}">${sgn(p.funding_usd,0,"")}</td><td class="${cls(p.pnl_usd)}">${sgn(p.pnl_usd,0,"")}</td><td class="${cls(p.pnl_pct)}">${sgn(p.pnl_pct)}</td><td>${last}</td></tr>`;
const t=now();$("sh-open").innerHTML=(f.open||[]).length?head+"Covers in</th></tr>"+f.open.map(p=>row(p,days(p.due_ts-t))).join(""):'<tr><td class="muted">No open shorts.</td></tr>';
$("sh-closed").innerHTML=(f.closed||[]).length?head+"Covered (UTC)</th></tr>"+f.closed.map(p=>row(p,`<span class="mono">${when(p.exit_ts)}</span>`)).join(""):'<tr><td class="muted">No closed shorts yet.</td></tr>';
$("sh-lcount").textContent=Object.entries(f.listing_counts||{}).map(([k,n])=>`${k} ${n}`).join(" · ");
$("sh-listings").innerHTML="<tr><th>Seen (UTC)</th><th class=\"l\">Venue</th><th class=\"l\">Token</th><th class=\"l\">Kind</th><th class=\"l\">Status</th><th class=\"l\">Reason</th></tr>"+
(f.listings||[]).map(r=>`<tr><td class="mono">${r.seen_ts?when(r.seen_ts):"-"}</td><td class="l">${esc(r.venue)}</td><td class="l book">${esc(r.base)}</td><td class="l">${esc(r.kind||"")}</td><td class="l"><span class="tag sm ${r.status==="entered"?"lime":r.status==="pending"?"warn":""}">${esc(r.status)}</span></td><td class="l muted">${esc(r.reason||"")}</td></tr>`).join("")}
/* meme market monitor: hourly rows + last 3 h against the past week, built by market_monitor.py */
const MK_RET=new Set(["market_mean","market_median","market_sized","rw_kept","rw_skipped","rw_gap","sz_picks_ideal","sz_real","sz_fill_gap","thin_mean","mid_mean","thick_mean","thin_sz_mean","sol_chg_pct","btc_chg_pct"]);
const MK_USD=new Set(["med_liq_usd","sol_usd","btc_usd"]);
const mkLabel=k=>((S.market&&S.market.metrics)||[]).find(m=>m[0]===k)?.[1]||k;
function mkVal(k,v){if(v==null)return"-";if(MK_RET.has(k))return`<span class="${cls(v)}">${sgn(v,1,k.endsWith("gap")?" pts":"%")}</span>`;
if(MK_USD.has(k))return fmt(v,0);if(k.endsWith("_pct"))return fmt(v,1,"%");return Math.abs(v)>=100?fmt(v,0):fmt(v,1)}
const zTag=z=>z==null?'<span class="muted">-</span>':`<span class="tag sm ${Math.abs(z)>=2?"warn":""}">${z>0?"+":"−"}${Math.abs(z).toFixed(1)}</span>`;
function marketState(){if(!S.marketEnabled)return["off","The market monitor is off: set TB_MARKET_MONITOR=1 on the Supermeme app."];
const m=S.market;if(!m||!m.rows.length)return["wait","Waiting for the monitor's first hours (it stores each hour about 15 minutes after it ends; the first run backfills)."];
if(now()-m.built_ts>600)return["stale",`The dashboard has not read the monitor's table since ${when(m.built_ts)} UTC (its read keeps failing; check the logs for "market monitor read failed"). The monitor itself may be fine.`];
if(now()-m.last_hour>3*3600+900){const s=m.status||{},hr=`The newest stored hour is ${when(m.last_hour).slice(0,11)}:00 UTC.`;
if(!s.ran)return["stale",`${hr} The monitor has no recorded run: its thread is not running (needs TB_MARKET_MONITOR=1 and the launch scorer, then a restart).`];
if(now()-s.ran>3*(m.poll_s||600))return["stale",`${hr} The monitor last ran at ${when(s.ran)} UTC and has not run since: its thread has stopped or is stuck. A restart brings it back.`];
if(s.error)return["stale",`${hr} The monitor runs but fails: ${s.error} (last success ${s.ok_ts?when(s.ok_ts)+" UTC":"never"}).`];
return["stale",`${hr} The monitor ran at ${when(s.ran)} UTC without error but stored nothing new: the launch scorer may have no new pools.`]}
return["ok",""]}
function renderTracker(T){const ids=["mk-trk-pass","mk-trk-books","mk-trk"];const books=T.books||{},names=Object.keys(books);if(!names.length){ids.forEach(i=>$(i).innerHTML="");$("mk-trk-h").textContent="";$("mk-trk-sub").textContent="No tracker summary yet: it is rebuilt by the market monitor every run (about every 10 minutes).";return}
const r=T.rule||{},usd=v=>v==null?"-":(v>0?"+$":v<0?"−$":"$")+Math.abs(v).toLocaleString(),f1=v=>v==null?"-":sgn(v,1,"");
$("mk-trk-sub").textContent=`Read only: nothing is switched. Each flag is one episode, measured from when it was confirmed (its streak's last hour stored) to when its close was stored. A rule passes with ${r.min_episodes} or more episodes of ${r.min_episode_trades}+ trades, a ${Math.round(100*(1-(r.alpha||0.1)))}% band (adjusted for the number of rules tested) clear of zero, and the same sign in both halves. Built ${when(T.built_ts)}.`;
const P=T.passing||[];$("mk-trk-pass").innerHTML=P.length?'<tr><th class="l">Book</th><th class="l">Measure</th><th class="l">Direction</th><th class="l">Verdict</th><th>Gap</th><th>Band</th><th>Episodes</th></tr>'+P.map(p=>`<tr><td class="l book">${esc(p.book)}</td><td class="l">${esc(p.label)}</td><td class="l">${p.direction==="up"?"↑ up":"↓ down"}</td><td class="l">${esc(p.verdict)}</td><td class="${cls(p.gap)}">${sgn(p.gap,1," pts")}</td><td>${f1(p.ci[0])}..${f1(p.ci[1])}</td><td>${p.usable}</td></tr>`).join(""):'<tr><td class="muted">No rule has passed yet. Expect 2-3 weeks of flags before any can.</td></tr>';
$("mk-trk-books").innerHTML='<tr><th class="l">Book</th><th>Trades</th><th>Result</th><th>Rules tested</th><th>Passing</th></tr>'+names.map(b=>{const v=books[b];return `<tr><td class="l book">${esc(b)}</td><td>${v.trades.toLocaleString()}</td><td class="${cls(v.pct)}">${sgn(v.pct)}</td><td>${v.tests}</td><td>${v.rules.filter(x=>x.passing).length}</td></tr>`}).join("");
const b0=names[0],v0=books[b0];$("mk-trk-h").textContent=`${b0} by measure`;
$("mk-trk").innerHTML=v0.rules.length?'<tr><th class="l">Measure</th><th class="l">Direction</th><th>Episodes</th><th>Trades in</th><th>In</th><th>Other</th><th>Gap</th><th>Band</th><th>Halves</th><th>6 h gap</th><th>Half size</th><th>Skip</th><th>Thin only</th><th>Double</th><th class="l">Verdict</th></tr>'+v0.rules.map(x=>{const w=x.whatif_usd||{};return `<tr><td class="l book">${esc(x.label)}</td><td class="l">${x.direction==="up"?"↑ up":"↓ down"}</td><td>${x.usable}/${x.episodes}</td><td>${x.trades_in}</td><td class="${cls(x.in_pct)}">${sgn(x.in_pct)}</td><td class="${cls(x.base_pct)}">${sgn(x.base_pct)}</td><td class="${cls(x.gap)}">${sgn(x.gap,1," pts")}</td><td>${x.ci?f1(x.ci[0])+".."+f1(x.ci[1]):"-"}</td><td>${x.halves?f1(x.halves[0])+" / "+f1(x.halves[1]):"-"}</td><td class="${cls(x.after6_gap)}">${sgn(x.after6_gap,1," pts")}</td><td class="${cls(w["half size"])}">${usd(w["half size"])}</td><td class="${cls(w.skip)}">${usd(w.skip)}</td><td class="${cls(w["thin pools only"])}">${usd(w["thin pools only"])}</td><td class="${cls(w.double)}">${usd(w.double)}</td><td class="l">${esc(x.verdict)}</td></tr>`}).join(""):'<tr><td class="muted">No flags yet.</td></tr>'}
function renderBands(){const B=(S.market&&S.market.bands)||{},sel=$("mk-bwin"),names=Object.keys(B);if(!names.length){$("mk-bands").innerHTML='<tr><td class="muted">No band data yet (rows built before the 8-band version are rebuilt on the next monitor run).</td></tr>';return}
if(sel.options.length!==names.length){const cur=sel.value||"whole life";sel.innerHTML=names.map(n=>`<option${n===cur?" selected":""}>${esc(n)}</option>`).join("");sel.onchange=renderBands}
const rows=B[sel.value]||[],pc=v=>v==null?"-":`<span class="${cls(v)}">${sgn(v)}</span>`,pl=v=>v==null?"-":fmt(v,1,"%"),usd=v=>`<span class="${cls(v)}">${v<0?"−":"+"}$${fmt(Math.abs(v),0)}</span>`;
const G=x=>`<th colspan="${x[1]}" style="text-align:center;border-left:2px solid var(--rule)">${x[0]}</th>`,L=' style="border-left:2px solid var(--rule)"';
$("mk-bands").innerHTML='<tr><th></th><th></th><th></th>'+[["Every pool (no filter)",5],["Rug-vs-win kept",7],["Skipped",2],["sz real",3]].map(G).join("")+'</tr>'+
`<tr><th class="l">Band</th><th>Pools</th><th>Share</th><th${L}>Mean</th><th>Win</th><th>Rugged</th><th>+50%</th><th>$ at $100</th><th${L}>Pools</th><th>Mean</th><th>Win</th><th>Rugged</th><th>+50%</th><th>$ at $100</th><th>vs every pool</th><th${L}>Mean</th><th>Gap</th><th${L}>n</th><th>sz</th><th>sz $</th></tr>`+
rows.filter(r=>r.pools||r.sz_n||r.band.startsWith("All")).map(r=>`<tr${r.band.startsWith("All")?' style="font-weight:700;border-top:2px solid var(--ink)"':""}><td class="l book">${esc(r.band)}</td><td>${fmt(r.pools,0)}</td><td>${pl(r.share_pct)}</td>`+
`<td${L}>${pc(r.mean_pct)}</td><td>${pl(r.win_pct)}</td><td>${pl(r.rugged_pct)}</td><td>${pl(r.big_pct)}</td><td>${usd(r.all_100_usd)}</td>`+
`<td${L}>${fmt(r.kept_n,0)}</td><td>${pc(r.kept_pct)}</td><td>${pl(r.kept_win_pct)}</td><td>${pl(r.kept_rugged_pct)}</td><td>${pl(r.kept_big_pct)}</td><td>${usd(r.kept_100_usd)}</td><td>${r.kept_vs_all==null?"-":`<span class="${cls(r.kept_vs_all)}">${sgn(r.kept_vs_all,1," pts")}</span>`}</td>`+
`<td${L}>${pc(r.skipped_pct)}</td><td>${r.gap==null?"-":`<span class="${cls(r.gap)}">${sgn(r.gap,1," pts")}</span>`}</td>`+
`<td${L}>${fmt(r.sz_n,0)}</td><td>${pc(r.sz_pct)}</td><td>${usd(r.sz_pnl)}</td></tr>`).join("")}
function renderMarket(){const[st,msg]=marketState();$("mk-note").innerHTML=st==="ok"?"":`<p class="note">${esc(msg)}</p>`;const m=S.market;
if(!m||!m.rows.length){["mk-stats","mk-shifts","mk-charts","mk-cmp","mk-hours","mk-imp","mk-flags","mk-flagsum","mk-bands","mk-trk-pass","mk-trk-books","mk-trk"].forEach(i=>$(i).innerHTML="");return}
const c=m.compare||{},rh=m.recent_h,wk=Math.round(m.baseline_h/24);
const tile=(k,l)=>{const x=c[k]||{};return[l,mkVal(k,x.now),`week ${mkVal(k,x.baseline)} · z ${x.z==null?"-":(x.z>0?"+":"−")+Math.abs(x.z).toFixed(1)}`]};
const shifts=Object.entries(c).filter(([,x])=>x.z!=null&&Math.abs(x.z)>=2).sort((a,b)=>Math.abs(b[1].z)-Math.abs(a[1].z));
tiles("mk-stats",[["Shifts now",fmt(shifts.length,0),`measures 2+ standard deviations from the past ${wk} days`],
tile("liquid","Liquid pools per hour"),tile("thin_pct","Thin pools (under $15k)"),tile("rug_pct","Rugged by minute 6"),
tile("market_mean","Market, ideal mean"),tile("rw_gap","Rug-vs-win gap"),tile("sz_real","sz real result")]);
$("mk-shift-sub").textContent=`The last ${rh} hours against the ${wk} days before${m.baseline_since?` (from ${when(m.baseline_since).slice(0,11)} UTC at the earliest)`:""}; sz measures count only from its first trade. z = how many standard deviations of ${rh}-hour windows the last ${rh} hours sit from the weekly mean.`;
$("mk-shifts").innerHTML=shifts.length?"<tr><th class=\"l\">Measure</th><th class=\"l\">Group</th><th>Last "+rh+" h</th><th>Past week</th><th>z</th></tr>"+
shifts.map(([k,x])=>`<tr><td class="l book">${esc(mkLabel(k))}</td><td class="l muted">${esc(x.group)}</td><td>${mkVal(k,x.now)}</td><td>${mkVal(k,x.baseline)}</td><td>${zTag(x.z)}</td></tr>`).join("")
:'<tr><td class="muted">Nothing is 2+ standard deviations from the past week.</td></tr>';
const F=m.flags||{open:[],recent:[],by_metric:[]},fr=m.flag_rule||{},hr=h=>when(h).slice(0,8)+"h";
$("mk-flag-sub").textContent=`A flag opens when a measure stays ${fr.z||2}+ standard deviations from the past week for ${fr.hours||2}+ hours in a row, and closes below ${fr.close_z||1.5}. Open flags first, then those closed in the past 7 days.`;
const fl=(f,open)=>`<tr><td class="l"><span class="tag sm ${open?"warn":""}">${open?"Open":"Closed"}</span></td><td class="l book">${esc(f.label)}</td><td class="l">${f.direction==="up"?"↑ up":"↓ down"}</td><td class="mono">${hr(f.opened_hour)}</td><td class="mono">${open?"-":hr(f.closed_hour)}</td><td>${f.hours}</td><td>${zTag(f.peak_z)}</td><td>${mkVal(f.metric,f.open_value)} vs ${mkVal(f.metric,f.baseline)}</td><td class="${cls(f.sz_pct)}">${f.sz_pct==null?"-":sgn(f.sz_pct)}</td><td>${f.sz_trades}</td><td class="${cls(f.market_pct)}">${f.market_pct==null?"-":sgn(f.market_pct)}</td></tr>`;
$("mk-flags").innerHTML=(F.open.length||F.recent.length)?'<tr><th class="l">State</th><th class="l">Measure</th><th class="l">Direction</th><th>From</th><th>To</th><th>Hours</th><th>Peak z</th><th>Value vs week</th><th>sz</th><th>sz trades</th><th>Market</th></tr>'+F.open.map(f=>fl(f,true)).join("")+F.recent.map(f=>fl(f,false)).join(""):'<tr><td class="muted">No flags yet.</td></tr>';
renderTracker(m.tracker||{});renderBands();$("mk-flagsum").innerHTML=F.by_metric.length?'<tr><th class="l">Measure</th><th class="l">Direction</th><th>Flags</th><th>Hours</th><th>sz in</th><th>sz other</th><th>Gap</th><th>Market in</th><th>Market other</th></tr>'+F.by_metric.map(g=>`<tr><td class="l book">${esc(g.label)}</td><td class="l">${g.direction==="up"?"↑ up":"↓ down"}</td><td>${g.flags}</td><td>${g.hours}</td><td class="${cls(g.in.sz_pct)}">${g.in.sz_pct==null?"-":sgn(g.in.sz_pct)}</td><td class="${cls(g.out.sz_pct)}">${g.out.sz_pct==null?"-":sgn(g.out.sz_pct)}</td><td class="${cls(g.sz_gap)}">${g.sz_gap==null?"-":sgn(g.sz_gap,1," pts")}</td><td class="${cls(g.in.market_pct)}">${g.in.market_pct==null?"-":sgn(g.in.market_pct)}</td><td class="${cls(g.out.market_pct)}">${g.out.market_pct==null?"-":sgn(g.out.market_pct)}</td></tr>`).join(""):'<tr><td class="muted">No flags yet.</td></tr>';
const rows=m.rows,pts=k=>rows.filter(r=>r[k]!=null&&!r.impaired).map(r=>[r.hour+1800,r[k]]);
const CH=[["Liquid pools per hour",[["liquid","pools"]],"liquid"],["Thin pools (under $15k), % of liquid",[["thin_pct","under $15k"]],"thin_pct"],
["Rugged by minute 6, %",[["rug_pct","rugged"]],"rug_pct"],["Median LP pull, seconds after creation",[["med_pull_s","pull second"]],"med_pull_s"],
["Ideal mean: every pool vs the sized market, %",[["market_mean","every pool"],["market_sized","sized like sz"]],"market_mean"],["sz real vs its picks at ideal, %",[["sz_real","sz real"],["sz_picks_ideal","sz picks, ideal"]],"sz_real"]];
$("mk-charts").innerHTML=CH.map((ch,i)=>`<section class="card chart"><p class="label eyebrow">Last ${Math.round((m.rows.length))} h</p><h2>${esc(ch[0])}</h2><p class="sub">Dashed: the past-week mean.</p><div id="mk-ch${i}"></div></section>`).join("");
CH.forEach((ch,i)=>{const base=(c[ch[2]]||{}).baseline;chart("mk-ch"+i,ch[1].map(([k,n])=>({name:n,pts:pts(k),ret:null})),base==null?0:base,"Not enough hours yet.")});
$("mk-cmp-sub").textContent=`Last ${rh} hours against the ${wk} days before; |z| of 2 or more is marked. Pooled measures (shares, means) weight each hour by its pools.`;
let h=`<tr><th class="l">Measure</th><th>Last ${rh} h</th><th>Past week</th><th>z</th></tr>`,g=null;
for(const[k,l,grp]of m.metrics){const x=c[k];if(!x||x.now==null)continue;if(grp!==g){g=grp;h+=`<tr><td class="l label muted" colspan="4">${esc(grp)}</td></tr>`}
h+=`<tr><td class="l">${esc(l)}</td><td>${mkVal(k,x.now)}</td><td>${mkVal(k,x.baseline)}</td><td>${zTag(x.z)}</td></tr>`}
$("mk-cmp").innerHTML=h;
const HC=[["pools","Pools"],["liquid","Liquid"],["thin_pct","<15k"],["mid_pct","15-25k"],["thick_pct","25k+"],["creators","Creators"],["top5_pct","Top 5"],["template_pct","Template"],["rug_pct","Rugged"],["med_pull_s","Pull s"],["big_win_pct","+50%"],["market_mean","Market"],["market_sized","Mkt sized"],["thin_mean","<15k mkt"],["rw_gap","RvW gap"],["sz_trades","sz n"],["sz_real","sz"],["btc_chg_pct","BTC"]];
$("mk-hours").innerHTML="<tr><th>Hour</th>"+HC.map(([,l])=>`<th>${l}</th>`).join("")+"</tr>"+
[...rows].reverse().slice(0,48).map(r=>`<tr${r.impaired?` class="muted" style="opacity:.45" title="${esc("Scorer impaired: "+(r.impaired_why||""))}"`:""}><td class="mono">${when(r.hour).slice(0,8)}h${r.impaired?" !":""}</td>`+HC.map(([k])=>`<td>${mkVal(k,r[k])}</td>`).join("")+"</tr>").join("");
const imp=m.impaired||[];$("mk-imp").innerHTML=imp.length?`<p class="note">Greyed hours (!) are left out of the comparison, the flags, the band totals and the charts: the scorer itself was impaired, so their pools are a biased subset. `+imp.map(x=>`${when(x.hour).slice(0,8)}h: ${esc(x.why||"")}`).join(" · ")+"</p>":""}
/* router */
function route(){const h=decodeURIComponent(location.hash.replace(/^#\/?/,"")),[v,...rest]=h.split("/");const arg=rest.join("/");
R.v=({ipo:"ipo",grad:"boxgrad",boxgrad:"boxgrad",dipbook:"boxdip",boxdip:"boxdip",supermeme:"overview",ledger:"ledger",books:"books",book:"book",family:"family",shorts:"shorts",drift:"drift",market:"market",wallets:"wallets",pools:"pools",settings:"settings"})[v]||"programs";R.arg=arg||null;LIM.b=LIM.f=200;
for(const m of document.querySelectorAll("main"))m.hidden=m.id!=="v-"+R.v;
const meme=["overview","ledger","books","book","family","market","wallets","pools","settings"].includes(R.v);$("subtabs").hidden=!meme;
document.querySelectorAll(".tabs:not(.sub) a").forEach(a=>a.classList.toggle("on",a.dataset.v===(meme?"supermeme":R.v)));
document.querySelectorAll(".tabs.sub a").forEach(a=>a.classList.toggle("on",a.dataset.v===R.v||(a.dataset.v==="books"&&(R.v==="book"||R.v==="family"))));
alignSub();window.scrollTo(0,0);render()}
/* the Supermeme sub menu starts under the Supermeme tab (its left rule on the tab's left rule); on narrow screens it keeps the page gutter */
function alignSub(){const s=$("subtabs"),t=$("tab-meme");if(s.hidden)return;s.style.paddingLeft="";
const x=t.getBoundingClientRect().left-s.getBoundingClientRect().left-2,w=[...s.children].reduce((a,c)=>a+c.offsetWidth,0);
const cs=getComputedStyle(s);if(x>parseFloat(cs.paddingLeft)&&x+w<=s.clientWidth-parseFloat(cs.paddingRight))s.style.paddingLeft=x+"px"}
function renderHealth(){const ok=S.health?Object.values(S.health).every(x=>x.ok):null;
$("health").innerHTML=`<span class="dot"></span>${ok==null?"Bot":ok?"Bot healthy":"Bot stalled"}`;$("health").className="tag "+(ok==null?"":ok?"ink":"neg")}
const SBTN="padding:4px 14px;border:2px solid #000;cursor:pointer;font:inherit;font-weight:700;margin-left:8px";
function canaryDo(a){if(a==="start"&&!confirm("Resume the real-money launch canary? It will start probing and committing again."))return;
fetch("api/canary/"+a,{method:"POST"}).then(r=>r.json()).then(d=>{if(d&&typeof d.halted==="boolean"){S.canaryHalted=d.halted;renderFeints()}else alert("Could not switch the canary"+(d&&d.error?": "+d.error:"."))}).catch(e=>alert("Could not reach the canary switch: "+e))}
function agoStr(s){return s<60?s+"s":s<3600?Math.round(s/60)+"m":Math.round(s/3600)+"h"}
function renderFeints(){const card=$("feint-card"),F=S.feints||[];if(!S.canary&&!F.length){card.hidden=true;return}card.hidden=false;
$("feint-switch").innerHTML=S.canaryHalted?`<span class="tag neg">HALTED</span><button onclick="canaryDo('start')" style="${SBTN};background:#c9f24d;color:#000">Start</button>`:`<span class="tag lime">running</span><button onclick="canaryDo('stop')" style="${SBTN};background:#000;color:#fff">Stop</button>`;
let alive=0,pulled=0,incon=0,last=0;const notes={};for(const f of F){if(f.verdict==="alive")alive++;else if(f.verdict==="pulled")pulled++;else{incon++;const n=f.note||"inconclusive";notes[n]=(notes[n]||0)+1}if(f.ts>last)last=f.ts}
const dec=alive+pulled,pr=dec?Math.round(100*pulled/dec):null,ago=last?Math.round(Date.now()/1000-last):null;
tiles("feint-tiles",[["Alive",`<span class="pos">${alive}</span>`,"liquidity held"],["Pulled",`<span class="neg">${pulled}</span>`,"pulled in reaction"],["Pulled rate",pr==null?"–":pr+"%","of alive + pulled"],["Inconclusive",String(incon),"probe not placed"],["Last feint",ago==null?"–":agoStr(ago)+" ago",ago!=null&&ago>600?"stalled? check the run":"since the last probe"],["Probes",String(F.length),"in the live feed"]]);
const nr=Object.entries(notes).sort((a,b)=>b[1]-a[1]);
$("feint-notes").innerHTML=`<tr><th class="l">Why inconclusive</th><th>n</th></tr>`+(nr.length?nr.map(([n,c])=>`<tr><td class="l">${esc(n)}</td><td>${c}</td></tr>`).join(""):`<tr><td class="muted">None</td></tr>`);
const rows=F.slice(-60).reverse();
$("feint-feed").innerHTML=`<tr><th>Time</th><th>Pool</th><th>Verdict</th><th class="l">Note</th></tr>`+(rows.length?rows.map(f=>{const t=new Date(f.ts*1000).toLocaleTimeString([],{hour:"2-digit",minute:"2-digit",second:"2-digit",hour12:false});const vc=f.verdict==="alive"?"pos":f.verdict==="pulled"?"neg":"muted";const pool=f.pool?`<a class="lk mono" href="https://dexscreener.com/solana/${encodeURIComponent(f.pool)}" target="_blank" rel="noopener">${esc(f.pool.slice(0,8))}</a>`:(f.token?`<span class="mono">${esc(f.token.slice(0,8))}</span>`:"–");return`<tr><td class="mono">${t}</td><td>${pool}</td><td class="${vc}">${esc(f.verdict||"?")}</td><td class="l">${esc(f.note||"")}</td></tr>`}).join(""):`<tr><td class="muted">No feints yet.</td></tr>`)}
const WRL={trading:"Trading",treasury:"Treasury",reserve:"Reserve"};
function walletLink(a){return a?`<a class="lk mono" href="https://solscan.io/account/${encodeURIComponent(a)}" target="_blank" rel="noopener">${esc(a.slice(0,4)+"…"+a.slice(-4))}</a>`:"–"}
// Which rotation wallet executed a probe/trade: show W{n} from the Wallets directory when known, else the short address. Links to solscan.
function walletNum(a){const live=(S.wallets&&S.wallets.live)||[];for(const w of live){if(w.address===a&&w.n!=null)return w.n}return null}
function walletCell(a){if(a==null||a==="")return'<span class="muted">—</span>';if(typeof a!=="string")return'<span class="mono" title="rotation wallet index">W'+a+'</span>';const n=walletNum(a);return`<a class="lk mono" href="https://solscan.io/account/${encodeURIComponent(a)}" target="_blank" rel="noopener" title="${esc(a)}">${n!=null?("W"+n):esc(a.slice(0,4))}</a>`}
function walletRow(w){return`<tr><td>${w.n!=null?w.n:'<span class="muted">—</span>'}</td><td>${esc(WRL[w.role]||w.role||"")}</td><td>${walletLink(w.address)}</td><td class="num">${w.sol!=null?fmt(w.sol,4):"–"}</td><td class="num">${w.txs!=null?w.txs:"–"}</td><td class="l">${esc(w.label||"")}</td></tr>`}
function renderWallets(){const W=S.wallets,note=$("w-note");
if(!W){note.innerHTML='<p class="note">Loading wallet balances…</p>';["w-tiles","w-live","w-arch"].forEach(i=>$(i).innerHTML="");return}
note.innerHTML=W.stale?`<p class="note">Balances may be stale${W.error?": "+esc(W.error):""}.</p>`:(W.error?`<p class="note">${esc(W.error)}</p>`:"");
const live=W.live||[],arch=W.archive||[],trading=live.filter(w=>w.role==="trading"),tre=live.find(w=>w.role==="treasury"),res=live.find(w=>w.role==="reserve");
const when=W.fetched_ts?new Date(W.fetched_ts*1000).toLocaleTimeString([],{hour12:false}):"–";
tiles("w-tiles",[["Trading wallets",String(trading.length),W.rotate?"rotating · "+(W.route||"direct"):(W.route||"direct")],["Trading SOL",fmt(W.trading_sol||0,3),"across the live set"],["Treasury",tre?fmt(tre.sol||0,3):"–","SOL · idle funds"],["Reserve",res?fmt(res.sol||0,3):"–","SOL · tops up wallets"],["Updated",when,"public RPC, each minute"]]);
$("w-live").innerHTML=`<tr><th>#</th><th>Role</th><th>Address</th><th>SOL</th><th>Txs</th><th class="l">Label</th></tr>`+(live.length?live.map(walletRow).join(""):`<tr><td class="muted">No wallets loaded (the canary may be off or no wallets file is set).</td></tr>`);
tuBuild(trading);checkRotate();checkTopup();checkSweep();
$("w-arch").innerHTML=`<tr><th>Address</th><th class="l">Label</th><th>SOL</th><th>First recorded</th></tr>`+(arch.length?arch.map(w=>`<tr><td>${walletLink(w.address)}</td><td class="l">${esc(w.label||"")}</td><td class="num">${w.sol!=null?fmt(w.sol,4):"–"}</td><td class="mono">${w.created?esc(String(w.created).slice(0,10)):"–"}</td></tr>`).join(""):`<tr><td class="muted">No archived wallets.</td></tr>`)}
const PLIQ=v=>v==null?"–":(Math.abs(v)>=1000?"$"+(v/1000).toFixed(1)+"k":"$"+v.toFixed(0));
const PAGE2=s=>s==null?"–":agoStr(Math.round(s));
// up to 6 minutes show the exact pool-age second (a seconds counter); coarser above
const PSEC=s=>s==null?"–":(s<=360?Math.round(s)+"s":agoStr(Math.round(s)));
const PPCT=r=>r==null?"–":(r>=0?"+":"")+(r*100).toFixed(0)+"%";
// one small badge in the Journey cell
function jtag(txt,cls,title){return '<span class="tag'+(cls?' '+cls:'')+'" style="font-size:10px" title="'+esc(title||'')+'">'+esc(txt)+'</span>'}
// the whole probe->entry journey as inline badges: probe verdict, ~48s watch, volatility gate, wallet gate, second
// probe, then the entry stage(s). Only stages the pool reached are shown; hover a badge for detail.
function journeyCell(r){const j=r.journey||{},b=[];
const pv=r.kind==="probe"?r.probe_verdict:r.verdict;
if(pv)b.push(jtag(pv,(pv==="ok"||pv==="alive")?"lime":(pv==="honeypot"||pv==="trapped"||pv==="pulled"||pv==="buy_failed")?"neg":"",(r.kind==="probe"?"1-slot probe":"feint")+" verdict"));
if(r.sent===false)b.push(jtag("no $ sent","","Caught by the free pre-buy simulation — nothing was broadcast, $0 committed."));
if(r.watch_verdict)b.push(jtag(r.watch_verdict==="survivor"?"surv":"rug",r.watch_verdict==="survivor"?"lime":"neg","~48s survival watch: "+r.watch_verdict));
const vg=j.vol_gate;if(vg)b.push(jtag("vol"+(vg.ok?"✓":"✗"),vg.ok?"lime":"neg","volatility gate"+(vg.range!=null?" — confirmation range "+(vg.range*100).toFixed(0)+"%":"")+(vg.ok?"":" (too flat, skipped)")));
const wg=j.wallet_gate;if(wg)b.push(jtag("wg"+(wg.ok?"✓":"✗"),wg.ok?"lime":"neg","wallet-pattern gate"+(wg.rank_pct!=null?" — rank "+(wg.rank_pct*100).toFixed(0)+"%":"")+(wg.reason&&wg.reason!=="ok"?" ("+wg.reason+")":"")+(wg.ok?"":" (riskiest k%, skipped)")));
if(j.probe2)b.push(jtag("p2"+(j.probe2==="ok"?"✓":"✗"),j.probe2==="ok"?"lime":"neg","second 1-slot probe: "+j.probe2));
(j.entry_stages||[]).forEach(s=>b.push(jtag(s==="hold_probe"?"HP":s==="final"?"F":s,"lime",s==="hold_probe"?"safe-zone hold-probe entry":s==="final"?"minute-6 commit":s)));
return b.length?b.join(" "):'<span class="muted">—</span>'}
// the REAL entry P&L: realised (proceeds / cost - 1) once exited, else the LIVE unrealized move while holding
// (marked ~), plus the minute-6 re-entry if a clean survivor got one; hover for the exit reason.
function holdCell(r){const t=r.real;if(!t)return '<span class="muted">—</span>';
let s;
if(t.open)s=t.live_ret!=null?'<span class="'+(t.live_ret>0?"pos":t.live_ret<0?"neg":"muted")+'" title="live, unrealized">~'+PPCT(t.live_ret)+'</span>':'<span class="muted">open</span>';
else s=t.ret==null?'<span class="muted">sold</span>':'<span class="'+(t.ret>0?"pos":t.ret<0?"neg":"muted")+'">'+PPCT(t.ret)+'</span>';
if(r.final&&r.final.ret!=null)s+=' <span class="sub">/ '+(r.final.ret>=0?"+":"")+(r.final.ret*100).toFixed(0)+'%</span>';
return '<span title="exit: '+esc(t.exit_reason||(t.open?"holding (live)":"?"))+'">'+s+'</span>'}
// a USD amount with sign + colour (fees/dust are negative; a running result can be either)
const USD2=v=>v==null?'<span class="muted">–</span>':'<span class="'+(v>0?"pos":v<0?"neg":"muted")+'">'+(v<0?"-$":"+$")+Math.abs(v).toFixed(2)+'</span>';
// a single plain-language Status for where the pool is in the journey (probe -> holding -> exited -> ...)
function statusCell(r){const t=r.lifecycle||"–";let c="muted";
if(/lost|loss|trapped|caught|no money|feint: pulled/.test(t))c="neg";else if(/safe|clean|win|alive|dodged|holding/.test(t))c="pos";
return '<b class="'+c+'">'+esc(t)+'</b>'}
// a per-trade kill switch: on an OPEN real canary position, sell now and stop all further rounds/re-entries on its pool
function abortBtn(r){if(!r.mint)return '';
// show the whole time a pool is actionable: holding a position, OR still in the pre-entry pipeline (probe / survivor
// wait / gates / survival gap) on a pool that has not been closed out or pulled-and-dodged. Hidden only once there is
// nothing left to stop (a closed trade, or a pulled pool we never entered).
var open=r.real&&r.real.open, closed=r.real&&!r.real.open;
var show=open||(!r.real&&!r.pulled);
if(!show)return '';
var t=open?"sell this position now and stop all further rounds on this pool":"cancel the pending probe / survivor-wait / entry on this pool before any money commits";
return '<button class="abort" title="'+t+'" onclick="abortTrade(\''+r.mint+'\')">Abort</button>'}
function abortTrade(mint){if(!confirm("Abort this pool NOW:\n• sell any open position\n• cancel any pending probe / survivor-wait / gate / entry on it\n\nReal money. The engine acts on its next 1-second pass."))return;
fetch("api/canary/abort",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({mint})}).then(r=>r.json()).then(d=>{if(!(d&&d.ok))alert((d&&d.msg)||"Abort failed.")}).catch(e=>alert("Could not reach the abort endpoint: "+e))}
function abortAll(){if(!confirm("ABORT EVERYTHING NOW:\n• kill switch on (no new probe / buy)\n• sell EVERY open canary position\n• cancel EVERY pending probe / survivor-wait / gate / entry on every pool\n\nReal money. The engine acts on its next 1-second pass. Press Start to resume later."))return;
fetch("api/canary/abort-all",{method:"POST",headers:{"Content-Type":"application/json"},body:"{}"}).then(r=>r.json()).then(d=>{alert((d&&d.msg)||(d&&d.ok?"Aborting everything.":"Abort-all failed."))}).catch(e=>alert("Could not reach the abort-all endpoint: "+e))}
// manual real-money entry on a tracked, still-alive pool (clean survivor OR a skipped pool with legs): typed size, TP, optional hold
function enterBtn(r){return (r.mint&&!r.pulled&&!(r.real&&r.real.open))?'<button class="abort" style="border-color:#000;background:#c9f24d;color:#000" title="enter this pool with real money: typed size, take-profit, optional hold time" onclick="enterTrade(\''+r.mint+'\',\''+(r.pool||'')+'\')">Enter</button>':''}
function enterTrade(mint,pool){const usd=prompt("REAL MONEY — enter "+mint.slice(0,8)+"\n\nSize in USD:","25");if(usd===null)return;
const tp=prompt("Take-profit % — sell when the pool price is up this much:","50");if(tp===null)return;
const hold=prompt("Hold time in seconds (optional backstop — leave blank for none):","");if(hold===null)return;
if(!confirm("Enter "+mint.slice(0,8)+" with $"+usd+", TP +"+tp+"%"+(hold?(", hold "+hold+"s"):"")+"?\n\nReal money. The engine fires on its next 1s pass; manage the exit with Abort."))return;
fetch("api/canary/enter",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({mint:mint,pool:pool||null,usd:parseFloat(usd),tp_pct:parseFloat(tp),hold_s:hold?parseFloat(hold):null})}).then(r=>r.json()).then(d=>alert((d&&d.msg)||"queued")).catch(e=>alert("Could not reach the enter endpoint: "+e))}
// after our safe-zone exit: did the pool stay liquid (clean) or rug (holding rug — we induced and dodged it)?
function afterCell(r){const v=r.reentry;
if(v==="clean")return jtag("clean","lime","pool stayed liquid after our safe-zone exit");
if(v==="holding_rug")return jtag("rugged after","","pool rugged after our safe-zone exit — the Status column says whether our trade got out (dodged) or not (caught)");
if((r.journey&&(r.journey.entry_stages||[]).includes("hold_probe")))return '<span class="muted" title="watching the pool after our safe-zone exit">…</span>';
return '<span class="muted">—</span>'}
const poolExpanded=new Set();  // pools whose ideal/hindsight detail row is open (kept across the 2s re-renders)
function togglePool(p){if(poolExpanded.has(p))poolExpanded.delete(p);else poolExpanded.add(p);renderPools()}
function poolRow(r){const t=r.real,win=t&&t.ret!=null&&t.ret>0,neg=t&&t.ret!=null&&t.ret<0;
const open=r.pool&&poolExpanded.has(r.pool);
const car=r.pool?`<button class="exp" title="ideal / hindsight numbers" onclick="togglePool('${r.pool}')">${open?"▾":"▸"}</button> `:"";
const lk=r.pool?`<a class="lk mono" href="https://dexscreener.com/solana/${encodeURIComponent(r.pool)}" target="_blank" rel="noopener">${esc((r.mint||r.pool).slice(0,8))}</a>`:esc((r.mint||"").slice(0,8));
const row=`<tr><td>${car}${lk}</td><td>${walletCell(r.wallet)}</td><td>${statusCell(r)}${abortBtn(r)}${enterBtn(r)}</td><td>${journeyCell(r)}</td><td class="num agelive" data-age="${r.pool_age_s!=null?r.pool_age_s:''}">${PSEC(r.pool_age_s)}</td><td class="num">${PSEC(r.probe_pool_age_s)}</td><td class="num">${PLIQ(r.liq_probe)}</td><td class="num">${PLIQ(r.live_liq)}</td><td class="num">${PLIQ(r.peak_liq)}</td><td class="num${r.pulled?' neg':''}">${r.pulled?PSEC(r.pull_pool_age_s):"–"}</td><td class="num">${t?PSEC(t.entry_pool_age_s):"–"}</td><td class="num${neg?' neg':win?' pos':''}">${holdCell(r)}</td><td>${afterCell(r)}</td><td class="num" title="fees + dust spent probing this pool (both 1-slot probes)">${USD2(r.probe_cost_usd)}</td><td class="num" title="running result: probe fees + entry P&L (live while holding)">${USD2(r.pnl_so_far)}</td></tr>`;
if(!open)return row;
const pnl25=r.pnl25!=null?(r.pnl25>=0?"+":"")+"$"+r.pnl25.toFixed(1):"–";
const conf='<span class="'+(r.conf_ret>0?'pos':r.conf_ret<0?'neg':'muted')+'">'+PPCT(r.conf_ret)+'</span>';
const best=(r.opt_age_s!=null?PSEC(r.opt_age_s)+" ":"")+'<span class="'+(r.opt_ret>0?'pos':r.opt_ret<0?'neg':'muted')+'">'+PPCT(r.opt_ret)+'</span>';
return row+`<tr class="pdetail"><td colspan="15"><span class="sub">ideal / hindsight — untouched-pool numbers that overstate the live edge: </span><b>$25 @ m6</b> ${pnl25} · <b>Enter @conf</b> ${conf} · <b>Best entry</b> ${best}</td></tr>`}
function canaryRotate(){const n=+($("rot-n").value||0),s=+($("rot-sol").value||0);
if(!(n>=1&&n<=10)){alert("Wallets must be between 1 and 10.");return}
if(!(s>=0.01&&s<=5)){alert("SOL per wallet must be between 0.01 and 5.");return}
if(!confirm(`Rotate to ${n} fresh wallets with ${s} SOL each?\n\nThis sweeps ALL current trading wallets and the treasury into a NEW treasury, mints ${n} new wallets and funds them (topping up from the reserve). The canary will be HALTED. You must restart the bot (fly deploy) to use the new wallets.`))return;
const go=$("rot-go");go.disabled=true;$("rot-log").hidden=false;$("rot-log").textContent="Starting the rotation…";
fetch("api/canary/rotate",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({wallets:n,sol:s})}).then(r=>r.json()).then(d=>{
if(d&&d.started){$("rot-log").textContent=(d.msg||"Started.")+"\n\n";pollRotate()}else{go.disabled=false;$("rot-log").textContent=(d&&(d.msg||d.error))||"Could not start the rotation."}
}).catch(e=>{go.disabled=false;$("rot-log").textContent="Could not reach the rotation endpoint: "+e})}
let rotPoll=false;
function pollRotate(){rotPoll=true;fetch("api/canary/rotate/log").then(r=>r.json()).then(d=>{
$("rot-log").hidden=false;$("rot-log").textContent=(d.log||"(no output yet)")+(d.running?"\n\n… running …":d.returncode===0?"\n\n✓ Done. Restart the bot (fly deploy), then press Start on the overview.":"\n\n✗ Rotation exited with code "+d.returncode+". Nothing was swapped if it failed before the final step — read the log.");
const lg=$("rot-log");lg.scrollTop=lg.scrollHeight;if(d.running)setTimeout(pollRotate,2000);else{rotPoll=false;$("rot-go").disabled=false}}).catch(()=>setTimeout(pollRotate,3000))}
function checkRotate(){if(rotPoll)return;fetch("api/canary/rotate/log").then(r=>r.json()).then(d=>{if(d&&d.started){$("rot-log").hidden=false;$("rot-log").textContent=d.log||"";if(d.running){$("rot-go").disabled=true;pollRotate()}}}).catch(()=>{})}
// Top-up: a target SOL level + a wallet picker (All, or individual W1..Wn). Rebuilt only when the wallet set changes, so a background re-render never clears the user's selection.
function tuBuild(trading){const el=$("tu-wallets");if(!el)return;const sig=trading.map(w=>w.n).join(",");if(el.dataset.sig===sig)return;el.dataset.sig=sig;
const box=(inner,label)=>`<label style="display:flex;align-items:center;gap:5px;font-weight:700;cursor:pointer"><input type="checkbox" ${inner}>${label}</label>`;
el.innerHTML=box('id="tu-all" checked onchange="tuAll()"','All')+trading.map(w=>box(`class="tu-w" data-n="${w.n}" disabled onchange="tuOne()"`,"W"+w.n)).join("")}
function tuAll(){const on=$("tu-all").checked;document.querySelectorAll(".tu-w").forEach(c=>{c.disabled=on;if(on)c.checked=false})}
function tuOne(){if([...document.querySelectorAll(".tu-w")].some(c=>c.checked))$("tu-all").checked=false}
function canaryTopUp(){const level=+($("tu-level").value||0);
if(!(level>=0.01&&level<=5)){alert("Target SOL must be between 0.01 and 5.");return}
let wallets="all";
if(!$("tu-all").checked){wallets=[...document.querySelectorAll(".tu-w")].filter(c=>c.checked).map(c=>+c.dataset.n);if(!wallets.length){alert("Pick at least one wallet, or tick All.");return}}
const which=wallets==="all"?"ALL trading wallets":"wallets "+wallets.join(", ");
if(!confirm(`Top up ${which} to ${level} SOL each?\n\nFunds come from the treasury (and the reserve if it is short). Safe while trading — no halt, no restart.`))return;
const go=$("tu-go");go.disabled=true;$("tu-log").hidden=false;$("tu-log").textContent="Starting the top-up…";
fetch("api/canary/topup",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({level,wallets})}).then(r=>r.json()).then(d=>{
if(d&&d.started){$("tu-log").textContent=(d.msg||"Started.")+"\n\n";pollTopup()}else{go.disabled=false;$("tu-log").textContent=(d&&(d.msg||d.error))||"Could not start the top-up."}
}).catch(e=>{go.disabled=false;$("tu-log").textContent="Could not reach the top-up endpoint: "+e})}
let tuPoll=false;
function pollTopup(){tuPoll=true;fetch("api/canary/topup/log").then(r=>r.json()).then(d=>{
$("tu-log").hidden=false;$("tu-log").textContent=(d.log||"(no output yet)")+(d.running?"\n\n… running …":d.returncode===0?"\n\n✓ Done. Balances refresh within a minute.":"\n\n✗ Top-up exited with code "+d.returncode+" — read the log.");
const lg=$("tu-log");lg.scrollTop=lg.scrollHeight;if(d.running)setTimeout(pollTopup,2000);else{tuPoll=false;$("tu-go").disabled=false}}).catch(()=>setTimeout(pollTopup,3000))}
function checkTopup(){if(tuPoll)return;fetch("api/canary/topup/log").then(r=>r.json()).then(d=>{if(d&&d.started){$("tu-log").hidden=false;$("tu-log").textContent=d.log||"";if(d.running){$("tu-go").disabled=true;pollTopup()}}}).catch(()=>{})}
let swPoll=false;
function canarySweep(){const go=$("sw-go");go.disabled=true;$("sw-log").hidden=false;$("sw-log").textContent="Starting the sweep…";
fetch("api/canary/sweep",{method:"POST"}).then(r=>r.json()).then(d=>{
if(d&&d.started){$("sw-log").textContent=(d.msg||"Started.")+"\n\n";pollSweep()}else{go.disabled=false;$("sw-log").textContent=(d&&(d.msg||d.error))||"Could not start the sweep."}
}).catch(e=>{go.disabled=false;$("sw-log").textContent="Could not reach the sweep endpoint: "+e})}
function pollSweep(){swPoll=true;fetch("api/canary/sweep/log").then(r=>r.json()).then(d=>{
$("sw-log").hidden=false;$("sw-log").textContent=(d.log||"(no output yet)")+(d.running?"\n\n… running …":d.returncode===0?"\n\n✓ Done. Balances refresh within a minute.":"\n\n✗ Sweep exited with code "+d.returncode+" — read the log.");
const lg=$("sw-log");lg.scrollTop=lg.scrollHeight;if(d.running)setTimeout(pollSweep,2000);else{swPoll=false;$("sw-go").disabled=false}}).catch(()=>setTimeout(pollSweep,3000))}
function checkSweep(){if(swPoll)return;fetch("api/canary/sweep/log").then(r=>r.json()).then(d=>{if(d&&d.started){$("sw-log").hidden=false;$("sw-log").textContent=d.log||"";if(d.running){$("sw-go").disabled=true;pollSweep()}}}).catch(()=>{})}
function csHoldParse(s){const out=[];(""+(s||"")).split(",").forEach(it=>{it=it.trim();if(!it)return;const p=it.split(":");const h=parseFloat(p[0]);if(isNaN(h)||h<=0)return;const w=(p.length>1&&p[1].trim()!=="")?parseFloat(p[1]):0;out.push([h,isNaN(w)?0:w])});return out}
function csHoldStr(rows){return rows.filter(r=>r[0]>0).map((r,i,a)=>i===a.length-1?(""+r[0]):(r[0]+":"+r[1])).join(",")}
function csHoldRowsHtml(rows){if(!rows.length)return '<div class="sub" style="margin:4px 0">No holds — using the Hold-for / pool-age sell.</div>';
const ni='width:66px;padding:5px 7px;border:2px solid var(--rule);background:var(--surface);color:var(--ink);font:inherit';
return rows.map(function(r,i){var last=i===rows.length-1;return '<div class="cshold-row" style="display:flex;gap:8px;align-items:center;margin:5px 0;flex-wrap:wrap"><span style="width:56px;font-weight:700">Hold '+(i+1)+'</span><input type="number" class="cshold-h" min="0.5" step="any" value="'+r[0]+'" style="'+ni+'"><span class="sub">s, wait</span><input type="number" class="cshold-w" min="0" step="any" value="'+r[1]+'" '+(last?'disabled title="the last wait is ignored"':'')+' style="'+ni+(last?';opacity:.45':'')+'"><span class="sub">s'+(last?' (ignored)':'')+'</span><button type="button" onclick="csHoldDel('+i+')" style="margin-left:auto;border:2px solid var(--rule);background:var(--surface);color:var(--ink);cursor:pointer;padding:3px 9px">×</button></div>'}).join("")}
function csHoldReadDom(){const c=$("cs-launch_canary_hold_schedule");if(!c)return [];return [].slice.call(c.querySelectorAll(".cshold-row")).map(function(row){var h=parseFloat(row.querySelector(".cshold-h").value);var w=parseFloat(row.querySelector(".cshold-w").value);return [isNaN(h)?0:h,isNaN(w)?0:w]})}
function csHoldRerender(rows){const c=$("cs-launch_canary_hold_schedule");if(c){c.innerHTML=csHoldRowsHtml(rows);csDirty()}}
function csHoldAdd(){const rows=csHoldReadDom();rows.push([6,4]);csHoldRerender(rows)}
function csHoldDel(i){const rows=csHoldReadDom();rows.splice(i,1);csHoldRerender(rows)}
function csVal(f){if(f.key==="launch_canary_hold_schedule")return csHoldStr(csHoldReadDom());const el=$("cs-"+f.key);if(!el)return S.cset.current[f.key];
if(f.type==="bool")return el.checked;if(f.type==="int")return Math.round(+el.value);if(f.type==="float")return +el.value;return el.value}
function csField(f){const v=S.cset.current[f.key],badge=f.live?'<span class="tag lime" style="font-size:10px">live</span>':'<span class="tag" style="font-size:10px">restart</span>';
if(f.key==="launch_canary_hold_schedule")return`<div style="padding:8px 0;border-bottom:1px solid var(--rule-soft)"><div style="font-weight:700">${esc(f.label)} ${badge}</div><div class="sub" style="margin:0 0 6px">${esc(f.help||"")}</div><div id="cs-${f.key}">${csHoldRowsHtml(csHoldParse(v))}</div><button type="button" onclick="csHoldAdd()" style="margin-top:6px;border:2px solid var(--rule);background:var(--surface);color:var(--ink);cursor:pointer;padding:5px 12px;font-weight:700">+ Add hold</button></div>`;
let input;if(f.type==="bool")input=`<input type="checkbox" id="cs-${f.key}" ${v?"checked":""} style="width:20px;height:20px">`;
else if(f.choices)input=`<select id="cs-${f.key}" style="padding:6px 8px;border:2px solid var(--rule);background:var(--surface);color:var(--ink);font:inherit">`+f.choices.map(c=>`<option ${c===v?"selected":""}>${esc(c)}</option>`).join("")+`</select>`;
else if(f.type==="str")input=`<input type="text" id="cs-${f.key}" value="${esc(""+(v==null?"":v))}" style="width:200px;padding:6px 8px;border:2px solid var(--rule);background:var(--surface);color:var(--ink);font:inherit">`;
else input=`<input type="number" id="cs-${f.key}" value="${v}" ${f.lo!=null?`min="${f.lo}"`:""} ${f.hi!=null?`max="${f.hi}"`:""} step="${f.type==="int"?1:"any"}" style="width:130px;padding:6px 8px;border:2px solid var(--rule);background:var(--surface);color:var(--ink);font:inherit">`;
return`<div style="display:flex;gap:12px;align-items:center;padding:8px 0;border-bottom:1px solid var(--rule-soft)"><div style="flex:1 1 260px;min-width:0"><div style="font-weight:700">${esc(f.label)} ${badge}</div><div class="sub" style="margin:0">${esc(f.help||"")}</div></div><div>${input}</div></div>`}
let csBuilt=false;
function renderSettings(){const note=$("cs-note");
if(!window._pbStarted){window._pbStarted=true;probePoll()}
if(!window._foStarted){window._foStarted=true;foPoll()}
if(!S.cset){if(!S.csetLoading){S.csetLoading=true;fetch("api/canary/settings").then(r=>r.json()).then(d=>{S.cset=d;S.csetLoading=false;csBuilt=false;render()}).catch(e=>{S.csetLoading=false;note.innerHTML='<p class="note neg">Could not load settings: '+esc(""+e)+'</p>'})}
if(!note.innerHTML)note.innerHTML='<p class="note">Loading settings…</p>';$("cs-presets").innerHTML="";$("cs-groups").innerHTML="";return}
if(csBuilt){csDirty();return}  // don't rebuild inputs under the user (background re-renders would wipe edits)
const C=S.cset;if(!note.dataset.kept)note.innerHTML=C.overlay?'<p class="note">Showing saved settings (a dashboard override is active; Reset returns to the deploy values).</p>':'';
$("cs-presets").innerHTML=Object.entries(C.presets).map(([k,p])=>`<button onclick="csPreset('${k}')" class="stat" style="text-align:left;border:2px solid var(--rule);cursor:pointer;background:var(--surface)"><span class="label">${esc(p.label)}</span><span class="h" style="white-space:normal">${esc(p.about)}</span></button>`).join("");
$("cs-groups").innerHTML=C.groups.map(g=>{const fs=C.fields.filter(f=>f.group===g);return`<section class="card"><p class="label eyebrow">${esc(g)}</p><h2>${esc(g)}</h2>${fs.map(csField).join("")}</section>`}).join("");
$("cs-groups").oninput=csDirty;$("cs-groups").onchange=csDirty;
$("dep-cmd").textContent=C.deploy_cmd?("will run: "+C.deploy_cmd):"no deploy command on this machine — deploy from your Mac";
$("dep-go").disabled=!C.deploy_cmd;csBuilt=true;csDirty();renderPasskeys()}
function csDiff(){const out={};for(const f of S.cset.fields){const v=csVal(f),c=S.cset.current[f.key];if(f.type==="bool"?(!!v!==!!c):(""+v!==""+c))out[f.key]={f,to:v,from:c}}return out}
function csDirty(){const d=csDiff(),n=Object.keys(d).length;$("cs-dirty").textContent=n?n+" unsaved change"+(n>1?"s":""):"No unsaved changes";csJourneyLater()}
let csJourneyT=null;
function csJourneyLater(){clearTimeout(csJourneyT);csJourneyT=setTimeout(csJourney,220)}
let csJourneyLast=null;
function csJourney(){if(!S.cset||!S.cset.fields)return;const state={};S.cset.fields.forEach(f=>{state[f.key]=csVal(f)});
const key=JSON.stringify(state);if(key===csJourneyLast)return;csJourneyLast=key;  // only re-fetch when a setting actually changed (background polls don't spam)
fetch("api/canary/journey",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({state})}).then(r=>r.json()).then(j=>{
const m=$("cs-journey-mode");if(m)m.textContent=(j.mode?("Mode: "+j.mode):"What each canary trade will do");
const el=$("cs-journey");if(!el)return;let idx=0;
el.innerHTML=(j.steps||[]).map(s=>{const on=!!s.on;if(on)idx++;
const chip=on?'display:inline-flex;align-items:center;justify-content:center;width:22px;height:22px;flex:none;border:2px solid #000;background:#c9f24d;color:#000;font-weight:800;font-size:12px':'display:inline-flex;align-items:center;justify-content:center;width:22px;height:22px;flex:none;border:2px solid var(--rule);color:var(--ink);font-weight:800;font-size:12px;opacity:.6';
return '<div style="display:flex;gap:10px;padding:7px 0;border-bottom:1px solid var(--rule-soft)'+(on?'':';opacity:.55')+'"><span style="'+chip+'">'+(on?idx:'–')+'</span><div style="min-width:0"><div style="font-weight:700">'+esc(s.title)+'</div><div class="sub" style="margin:0">'+esc(s.detail||"")+'</div></div></div>'}).join("")}).catch(()=>{})}
function csFmt(f,v){return f.type==="bool"?(v?"on":"off"):""+v}
function csSaveNote(cls,html){// show the save result BOTH beside the button (where the click happened) and at the top
const i=$("cs-save-note");if(i){i.className="sub "+(cls||"");i.innerHTML=html}
const n=$("cs-note");if(n){n.dataset.kept=1;n.innerHTML='<p class="note '+(cls||"")+'">'+html+'</p>'}}
function csSend(changes){
fetch("api/canary/settings",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({changes})}).then(r=>r.json().then(j=>({ok:r.ok,j}))).then(({ok,j})=>{
if(!ok){
// coherence rejection: offer to turn on the prerequisites and save in one go (but never re-flip a field the user just changed)
const needs=(j&&j.needs)||null;const offer=needs?Object.keys(needs).filter(k=>!(k in changes)):[];
if(offer.length){const labels=(j.need_labels&&j.need_labels.length?j.need_labels:offer).join(", ");
if(confirm((j.error||"This change needs other settings on.")+"\n\nTurn these on and save too?\n\n• "+labels)){
offer.forEach(k=>changes[k]=needs[k]);csSend(changes);return}}
csSaveNote("neg",esc(j.error||"Rejected — nothing saved."));return}
const cur={};S.cset.fields.forEach(f=>cur[f.key]=j.values[f.key]);S.cset.current=cur;S.cset.overlay=true;
const rb=(j.restart_needed||[]);csSaveNote("","Saved "+Object.keys(j.changed||{}).length+" change(s)."+(rb.length?" Restart the bot (fly deploy) for: "+rb.map(esc).join(", ")+".":" Live now."));csBuilt=false;render()})
.catch(e=>{csSaveNote("neg","Could not save: "+esc(""+e))})}
function canarySave(){const d=csDiff(),keys=Object.keys(d);if(!keys.length){alert("No changes to save.");return}
const lines=keys.map(k=>`• ${d[k].f.label}: ${csFmt(d[k].f,d[k].from)} → ${csFmt(d[k].f,d[k].to)}${d[k].f.live?"":"  (after restart)"}`).join("\n");
if(!confirm("Apply these canary changes?\n\n"+lines+"\n\nLive changes take effect immediately on the real-money canary; restart ones apply after fly deploy."))return;
const changes={};keys.forEach(k=>changes[k]=d[k].to);csSaveNote("","Saving…");csSend(changes)}
function csPreset(name){const p=S.cset.presets[name];if(!confirm('Apply preset "'+p.label+'"?\n\n'+p.about+'\n\nThis sets several canary settings at once on the real-money canary. You can review and adjust the fields after.'))return;
fetch("api/canary/settings",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({preset:name})}).then(r=>r.json().then(j=>({ok:r.ok,j}))).then(({ok,j})=>{
if(!ok){csSaveNote("neg",esc(j.error||"Rejected."));return}
const cur={};S.cset.fields.forEach(f=>cur[f.key]=j.values[f.key]);S.cset.current=cur;S.cset.overlay=true;
const rb=(j.restart_needed||[]);csSaveNote("","Preset applied ("+Object.keys(j.changed||{}).length+" change(s))."+(rb.length?" Restart for: "+rb.map(esc).join(", ")+".":""));csBuilt=false;render()})
.catch(e=>{csSaveNote("neg","Could not apply: "+esc(""+e))})}
function canaryReset(){if(!confirm("Reset every canary setting to the deploy (fly.toml) values and clear the dashboard override?"))return;
fetch("api/canary/settings",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({reset:true})}).then(r=>r.json()).then(j=>{const cur={};S.cset.fields.forEach(f=>cur[f.key]=j.values[f.key]);S.cset.current=cur;S.cset.overlay=false;$("cs-note").dataset.kept=1;$("cs-note").innerHTML='<p class="note">'+esc(j.msg||"Reset.")+'</p>';csBuilt=false;render()}).catch(e=>{$("cs-note").dataset.kept=1;$("cs-note").innerHTML='<p class="note neg">Could not reset: '+esc(""+e)+'</p>'})}
function flyDeploy(){const cmd=(S.cset&&S.cset.deploy_cmd)||null;
if(!cmd){alert("No deploy command on this machine. Deploy from your Mac with:\n\n  git pull && fly deploy");return}
if(!confirm("Deploy now?\n\nThis runs:\n  "+cmd+"\n\nThe machine will restart and this page will disconnect. Reload in a minute or two."))return;
const go=$("dep-go");go.disabled=true;$("dep-log").hidden=false;$("dep-log").textContent="Starting deploy…";
fetch("api/deploy",{method:"POST"}).then(r=>r.json()).then(d=>{if(d&&d.started){$("dep-log").textContent=(d.msg||"Started.")+"\n\n";pollDeploy()}else{go.disabled=false;$("dep-log").textContent=(d&&d.msg)||"Could not start the deploy."}}).catch(e=>{go.disabled=false;$("dep-log").textContent="Could not reach the deploy endpoint: "+e})}
function pollDeploy(){fetch("api/deploy/log").then(r=>r.json()).then(d=>{$("dep-log").textContent=(d.log||"(no output yet)")+(d.running?"\n\n… deploying …":d.returncode===0?"\n\n✓ Submitted. The machine is restarting — reload this page shortly.":"\n\n✗ Deploy exited with code "+d.returncode+".");const lg=$("dep-log");lg.scrollTop=lg.scrollHeight;if(d.running)setTimeout(pollDeploy,2000);else $("dep-go").disabled=false}).catch(()=>{$("dep-log").textContent+="\n\n(connection lost — the machine is likely restarting. Reload the page in a minute.)"})}
// --- passkeys (WebAuthn) ---
function b64urlToBuf(s){s=s.replace(/-/g,"+").replace(/_/g,"/");const pad=s.length%4?4-s.length%4:0;s+="=".repeat(pad);const bin=atob(s),b=new Uint8Array(bin.length);for(let i=0;i<bin.length;i++)b[i]=bin.charCodeAt(i);return b.buffer}
function bufToB64url(b){const bytes=new Uint8Array(b);let bin="";for(const x of bytes)bin+=String.fromCharCode(x);return btoa(bin).replace(/\+/g,"-").replace(/\//g,"_").replace(/=+$/,"")}
function probePoll(){if(R.v!=="settings"){window._pbStarted=false;return}renderProbe();clearTimeout(window._pbT);window._pbT=setTimeout(probePoll,5000)}
function renderProbe(){const t=$("pb-tiles");if(!t)return;fetch("api/canary/probes").then(r=>r.json()).then(d=>{
const wg=d.wallet_gate||{};const wtiles=wg.decisions?[["WG skipped",wg.skipped+" / "+wg.ranked],["WG skip rate",wg.skip_rate==null?"—":(wg.skip_rate*100).toFixed(0)+"%"],["WG fail-open",wg.fail_open]]:[];
t.innerHTML=[["Probed",d.probes],["Rugger",d.rugger],["Survivor",d.survivor],["Trip rate",d.trip_rate==null?"—":(d.trip_rate*100).toFixed(0)+"%"],["Blind revert",d.blind_revert_rate==null?"—":(d.blind_revert_rate*100).toFixed(0)+"%"],["Blind gap",d.blind_median_gap==null?"—":d.blind_median_gap],["Gaps 0/1/2+",d.gap_dist?(d.gap_dist["0"]+"/"+d.gap_dist["1"]+"/"+(d.gap_dist["2"]+d.gap_dist["3+"])):"—"],["Gap ≥2 (trap risk)",d.gap2_rate==null?"—":(d.gap2_rate*100).toFixed(0)+"%"],["Pending",d.pending]].concat(wtiles).map(([k,v])=>`<div class="stat"><div class="k">${k}</div><div class="v">${v}</div></div>`).join("");
const wr=wg.recent||[];$("pb-wg").innerHTML=wg.decisions?('<tr><th>Token</th><th>Decision</th><th>Reason</th><th>Rank %</th></tr>'+(wr.length?wr.map(r=>`<tr><td><a href="https://dexscreener.com/solana/${esc(r.token||"")}" target="_blank" rel="noopener" class="mono">${esc((r.token||"").slice(0,8))}</a></td><td class="${r.ok?'pos':'neg'}">${r.ok?'entered':'skipped'}</td><td class="sub">${esc(r.reason||"")}</td><td>${r.rank_pct==null?"—":(r.rank_pct*100).toFixed(0)+"%"}</td></tr>`).join(""):'')):'';
const rows=d.recent||[];$("pb-recent").innerHTML="<tr><th>Token</th><th>Wallet</th><th>Probe</th><th>Gap</th><th>Recovered SOL</th><th>Watch</th></tr>"+(rows.length?rows.map(r=>r.sent===false?`<tr><td><a href="https://dexscreener.com/solana/${esc(r.token||"")}" target="_blank" rel="noopener" class="mono">${esc((r.token||"").slice(0,8))}</a></td><td>${walletCell(r.wallet)}</td><td>${esc(r.probe||"")}</td><td colspan="3" class="sub" title="Caught by the free pre-buy simulation — no buy was broadcast, so $0 was at risk.">no money sent ($0 at risk)</td></tr>`:`<tr><td><a href="https://dexscreener.com/solana/${esc(r.token||"")}" target="_blank" rel="noopener" class="mono">${esc((r.token||"").slice(0,8))}</a></td><td>${walletCell(r.wallet)}</td><td>${esc(r.probe||"")}</td><td>${r.slot_gap==null?"—":r.slot_gap}</td><td>${r.recovered_sol==null?"—":r.recovered_sol}</td><td class="${r.watch==='rugger'?'neg':r.watch==='survivor'?'pos':''}">${esc(r.watch||"…")}</td></tr>`).join(""):'<tr><td colspan="6" class="sub">No probes yet. Enable the 1-slot probe preset and start the canary.</td></tr>')}).catch(()=>{})}
function probeOne(){const b=$("pb-one");b.disabled=true;$("pb-one-note").textContent="arming…";
fetch("api/canary/probe-one",{method:"POST"}).then(r=>r.json()).then(d=>{b.disabled=false;$("pb-one-note").textContent=d.msg||"armed."}).catch(e=>{b.disabled=false;$("pb-one-note").textContent="error: "+e})}
function probeAll(){if(!confirm("Probe every liquid pool continuously? This clears the kill switch and the one-at-a-time gate, so the canary probes each liquid candidate with real money (~$0.30 each)."))return;const b=$("pb-all");b.disabled=true;$("pb-one-note").textContent="starting…";
fetch("api/canary/probe-all",{method:"POST"}).then(r=>r.json()).then(d=>{b.disabled=false;$("pb-one-note").textContent=d.msg||"running."}).catch(e=>{b.disabled=false;$("pb-one-note").textContent="error: "+e})}
function probeSmoke(){const mint=$("pb-mint").value.trim();if(!mint){$("pb-smoke-note").textContent="enter a token mint";return}
const usd=parseFloat($("pb-usd").value)||1,pool=$("pb-pool").value.trim()||null;
if(!confirm("Run one REAL $"+usd+" probe on "+mint+"?\n\nIt buys and sells back in the next slot (~fee cost). Direct route only."))return;
const b=$("pb-smoke");b.disabled=true;$("pb-smoke-note").textContent="probing…";$("pb-smoke-out").hidden=false;$("pb-smoke-out").textContent="…";
fetch("api/canary/probe-smoke",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({mint,usd,pool})}).then(r=>r.json().then(j=>({ok:r.ok,j}))).then(({ok,j})=>{b.disabled=false;$("pb-smoke-note").textContent=ok?"done":"failed";$("pb-smoke-out").textContent=JSON.stringify(j,null,2);renderProbe()}).catch(e=>{b.disabled=false;$("pb-smoke-note").textContent="error";$("pb-smoke-out").textContent=""+e})}
function renderPasskeys(){const t=$("pk-list");if(!t)return;fetch("api/auth/passkeys").then(r=>r.json()).then(d=>{const ks=d.passkeys||[];t.innerHTML="<tr><th>Device</th><th>Added</th><th>Last used</th><th></th></tr>"+(ks.length?ks.map(k=>`<tr><td>${esc(k.label)}</td><td class="sub">${k.created?new Date(k.created*1000).toLocaleDateString():"—"}</td><td class="sub">${k.last_used?new Date(k.last_used*1000).toLocaleString():"never"}</td><td><button onclick="removePasskey('${esc(k.id)}')" style="padding:3px 10px;border:2px solid var(--rule);background:var(--surface);color:var(--ink);cursor:pointer;font:inherit;font-size:12px">Remove</button></td></tr>`).join(""):'<tr><td colspan="4" class="sub">No passkeys yet. Add this device to sign in without the link.</td></tr>')}).catch(()=>{})}
function addPasskey(){const note=$("pk-note"),btn=$("pk-add");if(!window.PublicKeyCredential){note.textContent="This browser has no passkey support.";return}
const label=($("pk-label").value||"").trim();btn.disabled=true;note.textContent="Follow your device prompt…";
fetch("api/auth/register/options").then(r=>r.json()).then(o=>{o.challenge=b64urlToBuf(o.challenge);o.user.id=b64urlToBuf(o.user.id);(o.excludeCredentials||[]).forEach(c=>c.id=b64urlToBuf(c.id));return navigator.credentials.create({publicKey:o})}).then(cred=>{
const body={id:cred.id,rawId:bufToB64url(cred.rawId),type:cred.type,response:{clientDataJSON:bufToB64url(cred.response.clientDataJSON),attestationObject:bufToB64url(cred.response.attestationObject),transports:cred.response.getTransports?cred.response.getTransports():[]},authenticatorAttachment:cred.authenticatorAttachment,clientExtensionResults:cred.getClientExtensionResults?cred.getClientExtensionResults():{}};
return fetch("api/auth/register/verify",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({credential:body,label})})}).then(r=>r.json().then(j=>({ok:r.ok,j}))).then(({ok,j})=>{btn.disabled=false;if(!ok){note.textContent=j.error||"Could not register.";return}note.textContent="Added.";$("pk-label").value="";renderPasskeys()}).catch(e=>{btn.disabled=false;note.textContent=(e&&e.name==="NotAllowedError")?"Cancelled.":("Error: "+e)})}
function removePasskey(id){if(!confirm("Remove this passkey? That device will no longer sign in."))return;
fetch("api/auth/passkeys/remove",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({id})}).then(r=>r.json()).then(()=>renderPasskeys()).catch(()=>{})}
function signOut(){fetch("api/auth/logout",{method:"POST"}).then(()=>location.reload()).catch(()=>location.reload())}
function renderPools(){const P=S.pools,note=$("p-note");
if(!P){note.innerHTML='<p class="note">Loading pool reserves…</p>';["p-tiles","p-tbl"].forEach(i=>$(i).innerHTML="");return}
const s=P.summary||{},rows=P.rows||[];const when=P.fetched_ts?agoStr(Math.max(0,Math.round(Date.now()/1000-P.fetched_ts)))+" ago":"–";
note.innerHTML=P.stale?`<p class="note neg">Live reserves stale${P.error?": "+esc(P.error):""}. Showing the last read.</p>`:"";
tiles("p-tiles",[["Pools",String(s.pools||0),(P.sol_usd?"SOL $"+P.sol_usd.toFixed(0)+" · ":"")+"updated "+when],["Survivors",String(s.survivor||0),(s.rugger||0)+" ruggers · alive at the ~48s watch"],["Real entries",String(s.real_entries||0),(s.real_open||0)+" open · "+(s.real_closed||0)+" exited (actual money)"],["Real result",s.real_mean!=null?(s.real_mean>=0?"+":"")+(s.real_mean*100).toFixed(0)+"%":"–",(s.real_pnl!=null?(s.real_pnl>=0?"+":"")+"$"+s.real_pnl.toFixed(1):"$0")+" over "+(s.real_closed||0)+" exited"],["After exit",(s.clean_after||0)+" / "+(s.holding_rug_after||0),"clean / rugged-after — did the pool rug once we were out (Status says if we dodged)"],["Probe fees",s.probe_cost_total!=null?(s.probe_cost_total<0?"-$":"+$")+Math.abs(s.probe_cost_total).toFixed(2):"$0","fees + dust spent probing every pool"],["Running",s.pnl_so_far_total!=null?(s.pnl_so_far_total<0?"-$":"+$")+Math.abs(s.pnl_so_far_total).toFixed(2):"$0","probe fees + entry P&L across all pools"],["$25 ideal",s.would_pnl25!=null?(s.would_pnl25>=0?"+":"")+"$"+s.would_pnl25.toFixed(0):"–","enter at confirmation → m6 (survivor entry "+(s.survivor_entry_mean!=null?(s.survivor_entry_mean>=0?"+":"")+(s.survivor_entry_mean*100).toFixed(0)+"%":"–")+", "+(s.would_pnl25_n||0)+" with a path)"]]);
const hc=s.survivor_hold_curve||{},hk=Object.keys(hc);
if(hk.length){$("p-hold-card").style.display="";$("p-hold").innerHTML='<tr><th class="l">Hold to</th><th>n</th><th>Mean</th><th>Median</th><th>Win</th><th>+100%</th></tr>'+hk.map(k=>{const c=hc[k];return `<tr><td class="l">minute ${k}</td><td class="num">${c.n}</td><td class="num ${c.mean>0?"pos":c.mean<0?"neg":"muted"}">${(c.mean>=0?"+":"")+(c.mean*100).toFixed(0)}%</td><td class="num">${(c.median>=0?"+":"")+(c.median*100).toFixed(0)}%</td><td class="num">${(c.win*100).toFixed(0)}%</td><td class="num">${(c.big*100).toFixed(0)}%</td></tr>`}).join("")}else{$("p-hold-card").style.display="none"}
const f=($("p-filter")||{}).value||"all";$("p-filter").onchange=render;
const show=rows.filter(r=>f==="entered"?!!r.real:f==="survivor"?r.watch_verdict==="survivor":f==="rugger"?r.watch_verdict==="rugger":f==="alive"?r.verdict==="alive":f==="pulled"?r.pulled:f==="live"?(r.pool_age_s!=null&&r.pool_age_s<1500&&!r.pulled):f==="win"?(r.real&&r.real.ret!=null&&r.real.ret>0):true);
$("p-tbl").innerHTML=`<tr><th class="l">Pool</th><th>Wallet</th><th class="l">Status</th><th class="l">Journey</th><th>Age</th><th>Probe@</th><th>Liq@4s</th><th>Live</th><th>Peak</th><th>Pulled@</th><th>Entry@</th><th title="entry P&L: realised once exited, else the live unrealized move while holding (~)">Entry P&L</th><th title="did the pool rug after our safe-zone exit?">After</th><th title="fees + dust spent probing this pool">Cost</th><th title="running result: probe fees + entry P&L">Running</th></tr>`+(show.length?show.map(poolRow).join(""):`<tr><td class="muted">No feinted pools in the window yet.</td></tr>`)}
function foPoll(){if(R.v!=="settings"){window._foStarted=false;return}renderFanout();clearTimeout(window._foT);window._foT=setTimeout(foPoll,10000)}
function foShort(a){return a?a.slice(0,4)+"…"+a.slice(-4):"–"}
function foSol(v){return v==null?"–":v.toFixed(4)}
function foUsd(v){v=v||0;return (v<0?"-":"+")+"$"+Math.abs(v).toFixed(2)}
function renderFanout(){if(!$("fo-tiles"))return;fetch("api/canary/fanout").then(r=>r.json()).then(d=>{S.fo=d;
const b=d.batch||{},c=d.canary||{},run=d.run||{};
const state=!c.enabled?"Book off":c.halted?"Stopped":"ARMED";
tiles("fo-tiles",[["Canary",state,d.armed?"buying every sz pick":"no new buys",d.armed],
["Engine",d.running?"Fan-out live":"Not running",d.running?(b.funded?"batch funded":"batch not funded")+(b.preparing?" · preparing next batch":"")+(b.recovering?" · recovering":""):"restart after the preset"],
["Canary wallet",foSol(d.reserve_sol)+" SOL","needs ~"+(d.need_sol||0).toFixed(2)+" SOL per batch"],
["Batch",foSol(d.batch_sol)+" SOL",(b.wallets||[]).length+" wallets + treasury"+(b.batches?" · "+b.batches+" rollovers":"")],
["Run",(run.trades||0)+" / "+(run.max_trades||"∞"),(run.closed||0)+" closed · "+foUsd(run.pnl)],
["Today",foUsd(c.realized_today),"daily stop $"+((c.limits||{}).daily_loss||0)+" · "+(c.open_positions||0)+" open"]]);
$("fo-checks").innerHTML=(d.checks||[]).map(k=>`<div style="padding:3px 0"><b class="${k.ok?"pos":"neg"}">${k.ok?"✓":"✗"}</b> ${esc(k.label)}${k.detail?` <span class="sub">(${esc(k.detail)})</span>`:""}</div>`).join("");
const sol=d.sol||{},rows=[];if(d.reserve)rows.push(["Canary wallet (funder)",d.reserve]);if(b.treasury)rows.push(["Treasury (this batch)",b.treasury]);(b.wallets||[]).forEach((w,i)=>rows.push(["Wallet "+(i+1),w]));
$("fo-wallets").innerHTML=rows.length?'<tr><th class="l">Role</th><th class="l">Address</th><th>SOL</th></tr>'+rows.map(([r,a])=>`<tr><td class="l">${esc(r)}</td><td class="l mono"><a class="lk" href="https://solscan.io/account/${esc(a)}" target="_blank" rel="noopener" title="${esc(a)}">${esc(foShort(a))}</a></td><td class="num">${foSol(sol[a])}</td></tr>`).join(""):'<tr><td class="sub">No batch yet: it is created on the first start of the fan-out engine.</td></tr>';
const tr=d.trades||[];$("fo-trades").innerHTML=tr.length?'<tr><th class="l">Token</th><th class="l">Opened</th><th>Cost</th><th title="sale proceeds minus cost">P&amp;L</th><th>Return</th><th class="l">Exit</th></tr>'+tr.map(t=>{const pnl=t.closed_at?t.pnl_usd:null;return`<tr><td class="l">${esc(t.symbol||foShort(t.token))}</td><td class="l">${new Date(t.opened_at*1000).toLocaleString([],{hour12:false})}</td><td class="num">$${(t.cost_usd||0).toFixed(2)}</td><td class="num ${pnl==null?"muted":pnl>=0?"pos":"neg"}">${pnl==null?"open":foUsd(pnl)}</td><td class="num ${pnl==null?"muted":pnl>=0?"pos":"neg"}">${pnl==null||!t.cost_usd?"":(pnl>=0?"+":"")+(pnl/t.cost_usd*100).toFixed(0)+"%"}</td><td class="l">${esc((t.exit_reason||"").replace(/_/g," "))}</td></tr>`}).join(""):'<tr><td class="sub">No canary trades yet.</td></tr>';
$("fo-events").textContent=(b.events||[]).slice().reverse().map(e=>new Date(e.ts*1000).toLocaleTimeString([],{hour12:false})+"  "+e.kind.padEnd(8)+" "+e.msg).join("\n")||(b.saved_only?"Engine not running the fan-out; showing the saved batch.":"");
const rc=d.recover||{};if(rc.running)$("fo-note").textContent="Recovering…";else if(rc.result&&!$("fo-note").dataset.hold)$("fo-note").textContent=rc.result.msg||"";
$("fo-start").disabled=!!d.armed;$("fo-stop").disabled=!c.enabled||!!c.halted;$("fo-recover").disabled=!c.halted||!!rc.running||!b.wallets;
}).catch(e=>{$("fo-note").textContent="Could not load the fan-out panel: "+e})}
function foMsg(t){const n=$("fo-note");n.dataset.hold=1;n.textContent=t;setTimeout(()=>{delete n.dataset.hold},15000)}
function foPreset(){if(!S.cset){foMsg("Settings still loading, try again in a second.");return}csPreset("sz_fanout")}
function foRestart(){const t=prompt("Restart the bot so the fan-out settings take effect?\n\nThe canary is halted first and the bot is back in about a minute (all books and the scorer restart too). Refused while a canary trade is open.\n\nType RESTART to confirm.");if(t!=="RESTART")return;
fetch("api/restart",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({confirm:t})}).then(r=>r.json()).then(d=>foMsg(d.msg||d.error||"")).catch(e=>foMsg("Could not reach the restart endpoint: "+e))}
function foStart(){const d=S.fo||{},bad=(d.checks||[]).filter(k=>!k.ok);
let q="START the real-money sz fan-out canary?\n\nEvery sz pick will buy $1 from each of 10 fresh wallets and sell at pool minute 6.\nCap "+((d.run||{}).max_trades||"∞")+" trades, daily stop $"+(((d.canary||{}).limits||{}).daily_loss||0)+".";
if(bad.length)q+="\n\nNOT READY:\n"+bad.map(k=>"✗ "+k.label).join("\n")+"\n\nArm anyway?";
q+="\n\nType ARM to confirm.";if(prompt(q)!=="ARM")return;
fetch("api/canary/start",{method:"POST"}).then(r=>r.json()).then(x=>{foMsg(x.msg||"");renderFanout()}).catch(e=>foMsg("Could not reach the canary switch: "+e))}
function foStop(){fetch("api/canary/stop",{method:"POST"}).then(r=>r.json()).then(x=>{foMsg(x.msg||"");renderFanout()}).catch(e=>foMsg("Could not reach the canary switch: "+e))}
function foRecover(){if(!confirm("Sweep the 10 wallets and the treasury back to the canary wallet?\n\nOnly runs while the canary is stopped and nothing is open. The next Start re-funds a batch from the canary wallet."))return;
fetch("api/canary/fanout/recover",{method:"POST"}).then(r=>r.json()).then(x=>{foMsg(x.msg||x.error||"");setTimeout(renderFanout,3000)}).catch(e=>foMsg("Could not reach the recover endpoint: "+e))}
function render(){renderHealth();renderFeints();
// The pool tracker / wallets / market / shorts / canary settings views do NOT depend on the books list, so they
// must render even before (or without) books -- gating them on S.books left the Pools tab blank when books were
// empty while the probe card (its own poller) still showed. Only the book-heavy views wait for books.
if(R.v==="pools")renderPools();else if(R.v==="wallets")renderWallets();else if(R.v==="market")renderMarket();else if(R.v==="shorts")renderShorts();else if(R.v==="drift")renderDrift();else if(R.v==="ipo")renderIpo();else if(R.v==="boxdip")renderBoxdip();else if(R.v==="boxgrad")renderBoxgrad();else if(R.v==="settings")renderSettings();
else if(!S.books.length){$("built").textContent="Updated "+new Date().toLocaleTimeString([],{hour12:false});return}
else if(R.v==="programs")renderPrograms();else if(R.v==="ledger")renderLedger();else if(R.v==="books")renderFams();else if(R.v==="book")renderBook(R.arg);else if(R.v==="family")renderFamily(R.arg);else renderOverview();
$("built").textContent="Updated "+new Date().toLocaleTimeString([],{hour12:false})}
function schedule(){if(!pending){pending=true;setTimeout(()=>{pending=false;render()},300)}}
function fill(f,isNew){const li=document.createElement("li");if(isNew)li.className="new";
const t=new Date(f.ts*1000).toLocaleTimeString([],{hour:"2-digit",minute:"2-digit",second:"2-digit",hour12:false});
const side=f.side==="buy"?'<span class="side buy">BUY</span>':'<span class="side">SELL</span>';
const right=f.side==="sell"?`<span class="r ${cls(f.ret_pct)}">${f.ret_pct==null?"part":sgn(f.ret_pct)}</span>`:`<span class="r">$${fmt(f.usd,0)}</span>`;
const why=f.side==="sell"&&f.reason?` · ${esc(f.reason.replace(/_/g," "))}`:"";
li.innerHTML=`<span class="t mono">${t}</span><span>${side}<b>${esc(f.symbol)}</b><span class="bk"><a class="lk" href="#/book/${encodeURIComponent(f.book)}">${esc(f.book)}</a>${why}</span></span>${right}`;
const feed=$("feed");feed.prepend(li);while(feed.children.length>300)feed.lastChild.remove()}
document.querySelectorAll("#win button").forEach(bt=>bt.onclick=()=>{win=+bt.dataset.w;document.querySelectorAll("#win button").forEach(x=>x.classList.toggle("on",x===bt));render()});
$("lf-fam").onchange=()=>{fillSelects();LIM.ledger=200;renderLedger()};
for(const id of["lf-book","lf-status"])$(id).onchange=()=>{LIM.ledger=200;renderLedger()};
$("lf-q").oninput=()=>{LIM.ledger=200;renderLedger()};
$("ledger-more").onclick=()=>{LIM.ledger+=200;renderLedger()};$("b-more").onclick=()=>{LIM.b+=200;render()};$("f-more").onclick=()=>{LIM.f+=200;render()};
window.addEventListener("hashchange",route);window.addEventListener("resize",alignSub);if(document.fonts)document.fonts.ready.then(alignSub);
setInterval(render,30000);
function connect(){const es=new EventSource("api/stream");
es.onopen=()=>{$("conn").innerHTML='<span class="dot"></span>Live';$("conn").className="tag lime"};
es.onerror=()=>{$("conn").innerHTML='<span class="dot"></span>Reconnecting';$("conn").className="tag neg"};
es.addEventListener("init",e=>{const d=JSON.parse(e.data);S.books=d.books;S.fams=d.families||[];S.cash=d.cash;S.stuck=d.stuck_after_s;S.pc=d.pos_cols;S.lc=d.launch_cols;
S.shortsEnabled=!!d.shorts_enabled;S.driftEnabled=!!d.drift_enabled;S.ipoEnabled=!!d.ipo_enabled;S.marketEnabled=!!d.market_enabled;S.canary=!!d.canary;S.canaryHalted=!!d.canary_halted;S.pos.clear();S.launch.clear();S.health=d.health;merge(d);fillSelects();render()});
es.addEventListener("shorts",e=>{S.shorts=JSON.parse(e.data);schedule()});
es.addEventListener("drift",e=>{S.drift=JSON.parse(e.data);schedule()});
es.addEventListener("ipo",e=>{S.ipo=JSON.parse(e.data);schedule()});
es.addEventListener("boxdip",e=>{S.boxdip=JSON.parse(e.data);S.boxdipAt=Date.now()/1000;schedule()});es.addEventListener("boxgrad",e=>{S.boxgrad=JSON.parse(e.data);S.boxgradAt=Date.now()/1000;schedule()});es.addEventListener("gradlive",e=>{S.gradlive=JSON.parse(e.data);if(R.v==="boxgrad"){renderGradLive();renderGradCrew()}});
es.addEventListener("market",e=>{S.market=JSON.parse(e.data);schedule()});
es.addEventListener("wallets",e=>{S.wallets=JSON.parse(e.data);schedule()});
es.addEventListener("pools",e=>{S.pools=JSON.parse(e.data);S.poolsAt=Date.now()/1000;schedule()});
es.addEventListener("delta",e=>{merge(JSON.parse(e.data));schedule()});
es.addEventListener("summary",e=>{S.extra=JSON.parse(e.data);const d=S.extra.downtime;$("foot").textContent=d?`${d.outages} outages, ${fmt(d.hours_offline,1)} h offline since start`:"";schedule()});
es.addEventListener("backlog",e=>{$("feed").innerHTML="";JSON.parse(e.data).forEach(f=>fill(f,false))});
es.addEventListener("fill",e=>fill(JSON.parse(e.data),true));
es.addEventListener("feintlog",e=>{S.feints=JSON.parse(e.data);schedule()});
es.addEventListener("feint",e=>{S.feints.push(JSON.parse(e.data));if(S.feints.length>500)S.feints.shift();schedule()})}
// tick the current pool AGE every second for young pools so you can watch the exact pool-age second.
// Anchored to the server's pool_age_s + browser-clock elapsed since the data arrived (a duration, so no clock skew).
function tickAges(){if(R.v!=="pools"||!S.pools)return;const el=Date.now()/1000-(S.poolsAt||Date.now()/1000);
document.querySelectorAll("#p-tbl td.agelive").forEach(td=>{const v=td.dataset.age;if(v==="")return;const a=+v+el;if(!isNaN(a))td.textContent=PSEC(a)})}
setInterval(tickAges,1000);
route();connect();
</script></body></html>"""


LOGIN_PAGE = r"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>MZFq · Sign in</title>
<style>
:root{--ink:#0a0a0a;--surface:#fff;--rule:#0a0a0a;--rule-soft:#d8d8d8;--sub:#555;--muted:#888;--lime:#c9f24d;--sunken:#f5f5f3}
@media(prefers-color-scheme:dark){:root{--ink:#f2f2f2;--surface:#0e0e0e;--rule:#f2f2f2;--rule-soft:#2a2a2a;--sub:#a6a6a6;--muted:#777;--sunken:#161616}}
*{box-sizing:border-box}
body{margin:0;min-height:100vh;background:var(--surface);color:var(--ink);
font:500 15px/1.6 "Archivo",system-ui,-apple-system,sans-serif;display:flex;justify-content:center}
.wrap{width:100%;max-width:640px;padding:40px 20px 56px}
header{display:flex;align-items:center;gap:12px;border-bottom:2px solid var(--rule);padding-bottom:16px}
.mk{width:44px;height:44px;flex:none}.mk .sq{fill:var(--ink)}.mk .z{fill:var(--surface)}
.word{font-size:26px;font-weight:800;letter-spacing:-.02em;line-height:1}
.desc{font-size:11px;font-weight:700;letter-spacing:.16em;color:var(--muted);margin-top:3px}
.eyebrow{font-size:11px;font-weight:800;letter-spacing:.16em;text-transform:uppercase;color:var(--muted);margin:30px 0 6px}
h1{font-size:30px;line-height:1.1;margin:0 0 8px;font-weight:800;letter-spacing:-.02em}
.lead{font-size:16px;color:var(--sub);margin:0}
.progs{display:grid;gap:14px;margin-top:14px}
.prog{border:2px solid var(--rule);padding:16px 18px}
.prog h2{font-size:17px;margin:0 0 4px;font-weight:800}
.prog p{font-size:14px;color:var(--sub);margin:0}
.tag{display:inline-block;font-size:11px;font-weight:700;letter-spacing:.04em;border:2px solid var(--rule-soft);padding:1px 7px;margin-left:8px;vertical-align:middle;color:var(--muted)}
.pts{list-style:none;padding:0;margin:10px 0 0;display:grid;gap:7px}
.pts li{font-size:13.5px;color:var(--sub);padding-left:18px;position:relative}
.pts li::before{content:"";position:absolute;left:0;top:8px;width:7px;height:7px;background:var(--lime);border:1.5px solid var(--ink)}
.signin{border:2px solid var(--rule);background:var(--sunken);padding:22px;margin-top:30px}
.signin h2{font-size:16px;margin:0 0 4px;font-weight:800}
.sub{color:var(--sub);font-size:13px;margin:0 0 16px}
button{width:100%;padding:13px;border:2px solid var(--ink);background:var(--lime);color:#000;cursor:pointer;
font:inherit;font-weight:800;font-size:15px}
button:disabled{opacity:.5;cursor:default}
.note{margin-top:14px;font-size:13px;color:var(--sub)}.neg{color:#c0392b}
footer{margin-top:28px;font-size:12px;color:var(--muted);border-top:1px solid var(--rule-soft);padding-top:14px}
code{font-family:ui-monospace,Menlo,monospace;font-size:12px}
</style></head><body>
<div class="wrap">
<header>
<svg class="mk" viewBox="0 0 100 100" aria-hidden="true"><rect class="sq" width="100" height="100"/><polygon class="z" points="24,26 76,26 76,39 38,61 76,61 76,74 24,74 24,61 62,39 24,39"/></svg>
<div><div class="word">MZFq</div><div class="desc">QUANT DESK</div></div>
</header>

<p class="eyebrow">Systematic trading</p>
<h1>Measured, risk-controlled strategies</h1>
<p class="lead">MZFq is the quant desk: each program holds its own strategies, run as paper books with the numbers tracked trade by trade. The edge comes from risk control and measurement, not hype.</p>

<p class="eyebrow">Programs</p>
<div class="progs">
<div class="prog">
<h2>Supermeme <span class="tag">on-chain</span></h2>
<p>Solana launch trading: pools are scored in their first seconds, filtered rug-vs-win and by pool size, then run as paper books. A tiny real-money canary probes live execution.</p>
<ul class="pts"><li>Second-4 launch scoring from on-chain data</li><li>Rug-vs-win and per-size-band filtering</li><li>Always-on meme market monitor</li></ul>
</div>
<div class="prog">
<h2>MZF Short Only <span class="tag">CEX</span></h2>
<p>Short-only strategies on centralised-exchange events. Strategy 1 shorts new listings into their post-listing decline, sized against open interest and funding.</p>
</div>
</div>

<div class="signin">
<h2>Private dashboard</h2>
<p class="sub">Sign in with your passkey — FaceID, TouchID, Windows Hello or a security key.</p>
<button id="go" onclick="login()">Sign in with passkey</button>
<p class="note" id="note"></p>
</div>

<footer>MZFq · internal quant desk. Everything here is research and paper trading; the canary trades minimal real size only to measure execution.</footer>
</div>
<script>
const $=i=>document.getElementById(i);
function b64urlToBuf(s){s=s.replace(/-/g,"+").replace(/_/g,"/");const pad=s.length%4?4-s.length%4:0;s+="=".repeat(pad);const bin=atob(s),b=new Uint8Array(bin.length);for(let i=0;i<bin.length;i++)b[i]=bin.charCodeAt(i);return b.buffer}
function bufToB64url(b){const bytes=new Uint8Array(b);let bin="";for(const x of bytes)bin+=String.fromCharCode(x);return btoa(bin).replace(/\+/g,"-").replace(/\//g,"_").replace(/=+$/,"")}
fetch("api/auth/status").then(r=>r.json()).then(d=>{if(!d.passkeys){$("go").disabled=true;$("note").innerHTML=d.token?'No passkeys registered yet. Open this page once with <code>?key=&lt;DASHBOARD_TOKEN&gt;</code>, then add a passkey under Supermeme → Canary → Passkeys.':'Not set up yet.'}}).catch(()=>{});
function login(){const go=$("go"),note=$("note");if(!window.PublicKeyCredential){note.textContent="This browser has no passkey support.";return}
go.disabled=true;note.textContent="Follow your device prompt…";
fetch("api/auth/login/options").then(r=>r.json()).then(o=>{o.challenge=b64urlToBuf(o.challenge);(o.allowCredentials||[]).forEach(c=>c.id=b64urlToBuf(c.id));return navigator.credentials.get({publicKey:o})}).then(a=>{
const body={id:a.id,rawId:bufToB64url(a.rawId),type:a.type,response:{clientDataJSON:bufToB64url(a.response.clientDataJSON),authenticatorData:bufToB64url(a.response.authenticatorData),signature:bufToB64url(a.response.signature),userHandle:a.response.userHandle?bufToB64url(a.response.userHandle):null},clientExtensionResults:a.getClientExtensionResults?a.getClientExtensionResults():{}};
return fetch("api/auth/login/verify",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({credential:body})})}).then(r=>r.json().then(j=>({ok:r.ok,j}))).then(({ok,j})=>{if(ok){location.reload()}else{go.disabled=false;$("note").className="note neg";$("note").textContent=j.error||"Sign-in failed."}}).catch(e=>{go.disabled=false;$("note").className="note neg";$("note").textContent=(e&&e.name==="NotAllowedError")?"Cancelled or timed out.":("Error: "+e)})}
</script></body></html>"""
