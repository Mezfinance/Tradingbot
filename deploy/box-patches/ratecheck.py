#!/usr/bin/env python3
"""12-26 (Jerome on the Helius free plan: 'I'm not turning anything on until it's working correctly'): read the
per-minute request rows that grad_arm (grad-rpc-min.jsonl) and gradlive (gradlive-rpc-min.jsonl) write, and say
whether the two processes together fit the plan.

    cd /root/ls/prev2 && ~/sv/bin/python ratecheck.py [--min 30] [--budget 33000]

Per minute: requests/s of each process and both together, HTTP status counts (anything but 200 is listed), history
(rts) calls and errors by kind, history credits; then the totals, a credits/day estimate and PASS / FAIL:

  PASS needs, over the window (>= 20 minutes from BOTH processes):
    - busiest minute, both processes together <= 8.5 requests/s (plan limit 10/s; minute averages hide seconds)
    - HTTP 429 = 0, and other non-200 replies <= 0.5% of requests
    - history errors <= 1% of history calls, and no curve left in history state 'error' at the end
    - estimated credits/day <= --budget (free plan 1M a month ~ 33,000/day; Developer 10M ~ 330,000/day)

Credits are estimated: history = the sniper's own count (10 per 100 full txs); gradlive getProgramAccounts and getAsset
10 each, every other request 1. READ-ONLY.
"""
import json
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
A_FILE, L_FILE = "grad-rpc-min.jsonl", "gradlive-rpc-min.jsonl"
HEAVY = {"getProgramAccounts": 10, "getAsset": 10}


def rows(path, since):
    out = []
    try:
        with open(path) as fh:
            for line in fh:
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                if r.get("t", 0) >= since:
                    out.append(r)
    except OSError:
        pass
    return out


def check(a_rows, l_rows, budget, out=print):
    by = {}
    for r in a_rows:
        by.setdefault(int(r["t"] // 60), {})["a"] = r
    for r in l_rows:
        by.setdefault(int(r["t"] // 60), {})["l"] = r
    http, req, h_calls, h_err, h_kinds, h_cred, l_cred, a_other = {}, 0, 0, 0, {}, 0, 0, 0
    worst = 0.0
    out("minute (UTC)  sniper/s  list/s  both/s  | HTTP not 200 | history calls err | trade open")
    for m in sorted(by):
        a, l = by[m].get("a") or {}, by[m].get("l") or {}
        ar, lr = a.get("rps") or 0.0, l.get("rps") or 0.0
        worst = max(worst, ar + lr)
        bad = {}
        for src in (a, l):
            for k, v in (src.get("http") or {}).items():
                http[k] = http.get(k, 0) + v
                if k != "200":
                    bad[k] = bad.get(k, 0) + v
        req += (a.get("requests") or 0) + (l.get("requests") or 0)
        h_calls += a.get("rts_calls") or 0
        h_err += a.get("rts_errors") or 0
        h_cred += a.get("rts_credits") or 0
        a_other += max(0, (a.get("requests") or 0) - (a.get("rts_calls") or 0))
        for k, v in (a.get("rts_err_kinds") or {}).items():
            h_kinds[k] = h_kinds.get(k, 0) + v
        for k, v in (l.get("calls") or {}).items():
            l_cred += v * HEAVY.get(k, 1)
        out("%s     %6.2f  %6.2f  %6.2f  | %-12s | %5d %3d %s | %s" % (
            time.strftime("%H:%M", time.gmtime(m * 60)), ar, lr, ar + lr, bad or "-", a.get("rts_calls") or 0,
            a.get("rts_errors") or 0, a.get("rts_err_kinds") or "", "yes" if a.get("trade_open") or l.get("trade_open")
            else ""))
    na, nl = len(a_rows), len(l_rows)
    mins = max(1, len(by))
    cred_day = (h_cred + l_cred + a_other) / mins * 1440
    n429 = http.get("429", 0)
    other = sum(v for k, v in http.items() if k not in ("200", "429"))
    end_state = (a_rows[-1].get("rts_state") or {}) if a_rows else {}
    errs_left = end_state.get("error", 0)
    out("")
    out("window: %d minutes | sniper rows %d, list rows %d | requests %d | HTTP %s" % (mins, na, nl, req, http or "-"))
    out("busiest minute both processes: %.2f req/s | history calls %d errors %d %s | history state now %s" % (
        worst, h_calls, h_err, h_kinds or "", end_state or "-"))
    out("credits/day est %.0f (history %.0f, list %.0f, sniper other %.0f) vs budget %d" % (
        cred_day, h_cred / mins * 1440, l_cred / mins * 1440, a_other / mins * 1440, budget))
    checks = [
        ("both processes ran >= 20 min", na >= 20 and nl >= 20),
        ("busiest minute <= 8.5 req/s", worst <= 8.5),
        ("HTTP 429 = 0", n429 == 0),
        ("other non-200 <= 0.5%", other <= 0.005 * max(1, req)),
        ("history errors <= 1% of calls", h_err <= 0.01 * max(1, h_calls)),
        ("no curve in history 'error'", errs_left == 0),
        ("credits/day <= budget", cred_day <= budget),
    ]
    for name, ok in checks:
        out("  %s  %s" % ("ok  " if ok else "FAIL", name))
    verdict = all(ok for _, ok in checks)
    out("RESULT: %s" % ("PASS" if verdict else "FAIL"))
    return verdict


def main(argv=None):  # pragma: no cover - box I/O
    a = list(sys.argv[1:] if argv is None else argv)
    opt = lambda k, d: a[a.index(k) + 1] if k in a else d  # noqa: E731
    mins = float(opt("--min", 30))
    budget = int(opt("--budget", 33000))
    d = opt("--dir", HERE)
    since = time.time() - mins * 60
    ok = check(rows(os.path.join(d, A_FILE), since), rows(os.path.join(d, L_FILE), since), budget)
    return 0 if ok else 2


if __name__ == "__main__":
    sys.exit(main())
