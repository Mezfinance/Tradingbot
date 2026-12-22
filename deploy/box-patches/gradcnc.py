#!/usr/bin/env python3
"""12-22 Jerome (top up a ride buy that left the curve open?): read-only. Every ride trade whose buy left the curve
open (exit curve_not_complete / completed meanwhile): cost, SOL left after our buy (est 85.005 - real quote), left as %
of cost, open wait, net, and seconds from our trade to the migration seen in shreds.
Usage: gradcnc.py grad-ride.jsonl"""
import json,sys,time
rows=[]; mig={}
for l in open(sys.argv[1],'rb'):
    try: r=json.loads(l)
    except Exception: continue
    k=r.get("kind")
    if k=="garm_shred_mig": mig.setdefault(r.get("curve"),[]).append(r.get("t") or 0)
    elif k=="garm_trade" and r.get("ride") and (r.get("exit")=="curve_not_complete" or r.get("curve_completed_meanwhile") or (r.get("curve_after_buy") or {}).get("complete") is False):
        rows.append(r)
print("time_utc mint trig cost_sol left_sol_est left_pct_of_cost wait_s net_sol exit meanwhile mig_after_s")
for r in rows:
    cab=r.get("curve_after_buy") or {}; rq=cab.get("rq"); c=(r.get("cost_lam") or 0)/1e9
    left=round(85.005-rq/1e9,3) if rq else None
    t=r.get("t") or 0
    ma=[m-t for m in mig.get(r.get("curve"),[]) if m>=t]
    print(time.strftime("%m-%d %H:%M",time.gmtime(t)), (r.get("mint") or "")[:8], r.get("trigger"), round(c,3), left,
          (round(100*left/c,1) if left is not None and c else None), r.get("open_wait_s"), r.get("true_net_sol"),
          r.get("exit"), r.get("curve_completed_meanwhile"), (round(min(ma),1) if ma else None))
