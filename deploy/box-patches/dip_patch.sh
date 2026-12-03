#!/bin/sh
# dip_patch.sh (12-03): live dip-buy mode for the prev2 runner. Idempotent, anchored, backs up, byte-compiles.
#   probe.py         : SIZE_POOL_FRAC env -> buy = that fraction of the pool's SOL reserve at the fire (no max);
#                      TRADE records gain lam (lamports bought) and true_net. Unset = old sizing, unchanged.
#   run_localshred.py: --dip (+ --dip-lo/--dip-hi/--dip-hold/--dip-size/--dip-min-sol/--dip-out). Gate fires are
#                      ignored; dip_feed.DipFeed (Helius WS vault reserves) fires dip_trigger fires into the same
#                      executor (--fire CONFIRM=1) or logs them only (measure).
# Usage: sh dip_patch.sh /root/ls/probe.py /root/ls/prev2/run_localshred.py
set -e
PROBE="${1:-/root/ls/probe.py}"
RUNNER="${2:-/root/ls/prev2/run_localshred.py}"
PY="${PY:-$HOME/sv/bin/python}"
[ -x "$PY" ] || PY=python3
"$PY" - "$PROBE" "$RUNNER" <<'PYEOF'
import py_compile, shutil, sys, time

def patch(path, edits, marker):
    src = open(path).read()
    if marker in src:
        print("%s: already patched (%s), skipping" % (path, marker))
        return
    out = src
    for old, new in edits:
        n = out.count(old)
        if n != 1:
            sys.exit("%s: anchor found %d times, nothing written:\n%s" % (path, n, old[:120]))
        out = out.replace(old, new)
    bak = "%s.bak-dip-%s" % (path, time.strftime("%Y%m%d%H%M%S"))
    shutil.copy2(path, bak)
    open(path, "w").write(out)
    try:
        py_compile.compile(path, doraise=True)
    except py_compile.PyCompileError as e:
        shutil.copy2(bak, path)
        sys.exit("%s: compile failed, restored from %s: %s" % (path, bak, e))
    print("%s: patched (backup %s)" % (path, bak))

probe_path, runner_path = sys.argv[1], sys.argv[2]

patch(probe_path, [
    ("        lam = int(min(self.usd, 0.02 * _liq_usd) / _su * 1e9)  # MAX_TRADE_USD (FRONT_USD) capped at 2% of liq\n",
     "        lam = int(min(self.usd, 0.02 * _liq_usd) / _su * 1e9)  # MAX_TRADE_USD (FRONT_USD) capped at 2% of liq\n"
     "        _spf = float(os.environ.get(\"SIZE_POOL_FRAC\", \"0\") or 0)   # dip patch: size = this x pool SOL, no max\n"
     "        if _spf > 0:\n"
     "            lam = int(_spf * _sol_res)\n"),
    ("                \"buy_pos\": buy_pos, \"block_txs\": block_txs, \"proc_ms\": proc_ms}\n",
     "                \"buy_pos\": buy_pos, \"block_txs\": block_txs, \"proc_ms\": proc_ms,\n"
     "                \"lam\": lam, \"true_net\": true_net, \"sol_res\": _sol_res}\n"),
], "SIZE_POOL_FRAC")

patch(runner_path, [
    ("    args = ap.parse_args()\n",
     "    ap.add_argument(\"--dip\", action=\"store_true\", help=\"dip-buy mode (12-03): fire on a lo..hi single-slot DOWN move read from Helius WS vault reserves; gate fires are ignored\")\n"
     "    ap.add_argument(\"--dip-lo\", type=float, default=0.20)\n"
     "    ap.add_argument(\"--dip-hi\", type=float, default=0.30)\n"
     "    ap.add_argument(\"--dip-hold\", type=int, default=3, help=\"study hold label (slots); the real exit timing is GAP_DELAY_S\")\n"
     "    ap.add_argument(\"--dip-size\", type=float, default=0.002, help=\"buy size as a fraction of the pool's SOL at the fire (no max)\")\n"
     "    ap.add_argument(\"--dip-min-sol\", type=float, default=20.0)\n"
     "    ap.add_argument(\"--dip-out\", default=\"dip-fires.jsonl\", help=\"dip fires + their mid-to-mid results\")\n"
     "    args = ap.parse_args()\n"),
    ("    def on_fire(sig):\n        writer(sig)\n",
     "    def on_fire(sig):\n        if args.dip:                                          # dip mode: the gate only feeds discovery\n            return\n        writer(sig)\n"),
    ("    consumer = lc.Consumer(gate, tier=args.tier, on_fire=on_fire,\n",
     "    dipfeed = None\n"
     "    if args.dip:\n"
     "        import base64 as _db64, threading as _dth, urllib.request as _dur  # noqa: WPS433\n"
     "        import dip_trigger as _dt, dip_feed as _df  # noqa: WPS433  (box-flat, in prev2/)\n"
     "        _dkey = os.environ.get(\"HELIUS_API_KEY\")\n"
     "        if not _dkey:\n"
     "            raise SystemExit(\"--dip needs $HELIUS_API_KEY (research key) in the box env (~/.shredenv)\")\n"
     "        _drpc = \"https://mainnet.helius-rpc.com/?api-key=\" + _dkey\n"
     "        os.environ[\"SIZE_POOL_FRAC\"] = str(args.dip_size)   # probe.py sizes each buy from its own fire-time read\n"
     "        def _dfetch(pool):\n"
     "            body = json.dumps({\"jsonrpc\": \"2.0\", \"id\": 1, \"method\": \"getAccountInfo\",\n"
     "                               \"params\": [pool, {\"encoding\": \"base64\", \"commitment\": \"confirmed\"}]}).encode()\n"
     "            req = _dur.Request(_drpc, data=body, headers={\"Content-Type\": \"application/json\"})\n"
     "            r = json.load(_dur.urlopen(req, timeout=8))\n"
     "            val = (r.get(\"result\") or {}).get(\"value\")\n"
     "            return _db64.b64decode(val[\"data\"][0]) if val else None\n"
     "        def _dwrite(rec):\n"
     "            with open(args.dip_out, \"a\") as fh:\n"
     "                fh.write(json.dumps(rec) + \"\\n\")\n"
     "        def _dip_fire(f):\n"
     "            n[\"fires\"] += 1\n"
     "            _dwrite(dict(f, kind=\"dip\"))\n"
     "            print(\"[dip #%d] %s slot %s move %+.1f%% sol %.1f size %.4f SOL -> entry %s exit %s\" % (\n"
     "                n[\"fires\"], f[\"pool\"][:8], f[\"slot\"], 100 * f[\"move_fire\"], f[\"sol\"] / 1e9,\n"
     "                f[\"size_lamports\"] / 1e9, f[\"entry_slot\"], f[\"exit_slot\"]), flush=True)\n"
     "            if executor is not None:\n"
     "                try:\n"
     "                    executor.trade(f[\"pool\"], f.get(\"token_mint\"), f[\"entry_slot\"], f[\"exit_slot\"], f[\"hold\"])\n"
     "                except Exception as e:\n"
     "                    print(\"[dip] TRADE ERROR %r\" % (e,), flush=True)\n"
     "        def _dip_result(r):\n"
     "            _dwrite(dict(r, kind=\"dip_mid\"))\n"
     "            print(\"[dip-mid] %s slot %s close %s in-band %s mid net %+.2f%% trap %s\" % (\n"
     "                r[\"pool\"][:8], r[\"slot\"], (\"%+.1f%%\" % (100 * r[\"move_close\"])) if r[\"move_close\"] is not None else \"-\",\n"
     "                r[\"in_band_at_close\"], 100 * r[\"mid_net\"], r[\"trap\"]), flush=True)\n"
     "        _trig = _dt.DipTrigger(_dip_fire, lo=args.dip_lo, hi=args.dip_hi, min_sol=int(args.dip_min_sol * 1e9),\n"
     "                               size_frac=args.dip_size, hold=args.dip_hold, on_result=_dip_result)\n"
     "        dipfeed = _df.DipFeed(_df.ws_url_from_env(), _dfetch, _trig, is_armed=(arm.is_armed if arm else None),\n"
     "                              log=lambda s: print(s, flush=True))\n"
     "        _dth.Thread(target=dipfeed.run, daemon=True).start()\n"
     "        print(\"[dip] ON: %.0f-%.0f%% down at N, hold %d, size %.2f%% of pool SOL (no max), min %.0f SOL, %s -> %s\" % (\n"
     "            100 * args.dip_lo, 100 * args.dip_hi, args.dip_hold, 100 * args.dip_size, args.dip_min_sol,\n"
     "            \"LIVE (--fire)\" if executor is not None else \"measure only\", args.dip_out), flush=True)\n"
     "    consumer = lc.Consumer(gate, tier=args.tier, on_fire=on_fire,\n"),
    ("                           on_pool=(arm.schedule if arm else None),\n",
     "                           on_pool=(dipfeed.add_pool_with(arm.schedule if arm else None) if dipfeed\n"
     "                                    else (arm.schedule if arm else None)),\n"),
], "--dip-size")
PYEOF
