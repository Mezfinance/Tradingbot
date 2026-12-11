#!/bin/sh
# fullsell_patch.sh (12-11, Jerome "yes" after the armed no-Jito run lost ~38% on 3 of 4 trades).
# Cause: probe.py quoted each buy on a stale PRE-dip pool read (_fast_state RPC), so the buy got 1.6-1.75x the quoted
# tokens, the pre-signed fast sell only sold min_out (0.95 x quote = ~60% of the bag) at hold 3, and the other ~40% was
# sold by the cleanup step a few slots later into pools that had crashed to ~1-2% of entry.
# Fix, two files (run once each; idempotent, backups, abort without writing on a missing/duplicate anchor, compile check):
#   probe.py  (/root/ls/probe.py):  (1) size, quote and entry price use the trigger's post-dip vault reserves handed over
#             by the runner (FIRE_RES, <= FIRE_RES_MAX_AGE_S old, else the RPC read with a [fullsell] warning);
#             (2) the fast sell re-reads our token balance (processed) just before the GAP_DELAY_S mark and signs the sell for
#             the WHOLE balance, sent at the same moment as before (FULLSELL=0 = old pre-signed min_out sell).
#   runner    (/root/ls/prev2/run_localshred.py): hands each dip fire's post-dip reserves to probe.FIRE_RES (live runs
#             only) and the [dip #] line prints the size actually traded (capped at DIP_MAX_SOL).
# Usage: sh fullsell_patch.sh /root/ls/probe.py /root/ls/prev2/run_localshred.py
PROBE="${1:-/root/ls/probe.py}"
RUNNER="${2:-/root/ls/prev2/run_localshred.py}"
PY="${PY:-$HOME/sv/bin/python}"
[ -x "$PY" ] || PY=python3
"$PY" - "$PROBE" "$RUNNER" <<'PYEOF'
import py_compile, shutil, sys, time

def patch(path, marker, R):
    src = open(path).read()
    if marker in src:
        print("%s: already patched (%s), skipping" % (path, marker)); return True
    for old, _ in R:
        c = src.count(old)
        if c != 1:
            print("ABORT %s: anchor found %d times (need 1), file untouched:\n  %r" % (path, c, old[:120])); return False
    out = src
    for old, new in R:
        out = out.replace(old, new, 1)
    bak = path + ".bak-fullsell-" + time.strftime("%Y%m%d%H%M%S")
    shutil.copy2(path, bak)
    open(path, "w").write(out)
    try:
        py_compile.compile(path, doraise=True)
    except Exception as e:
        shutil.copy2(bak, path); print("ABORT %s: compile failed (%s), backup restored" % (path, e)); return False
    print("patched %s (backup %s)" % (path, bak)); return True

P = []
P.append(("import sandwich as S\n",
"""import sandwich as S
FIRE_RES = {}                                             # fullsell patch: pool -> (sol, tok, t) post-dip reserves from the trigger
"""))
P.append(("        _sol_res, _tok_res = self._reserves(st)               # fire-time reserves (_sol_res in lamports)\n",
"""        _sol_res, _tok_res = self._reserves(st)               # fire-time reserves (_sol_res in lamports)
        _fr = FIRE_RES.pop(pool, None)                        # fullsell patch: the trigger's post-dip vault reserves
        self._fr_used = bool(_fr and _fr[0] > 0 and _fr[1] > 0
                             and time.time() - _fr[2] <= float(os.environ.get("FIRE_RES_MAX_AGE_S", "5")))
        if self._fr_used:
            if abs(_sol_res / _fr[0] - 1.0) > 0.02:
                print("[fullsell] %s RPC read %.2f SOL vs trigger %.2f SOL: quoting on the trigger's (post-dip) reserves"
                      % (pool[:8], _sol_res / 1e9, _fr[0] / 1e9), flush=True)
            _sol_res, _tok_res = int(_fr[0]), int(_fr[1])
        else:
            print("[fullsell] %s no fresh trigger reserves, quoting on the RPC read" % pool[:8], flush=True)
"""))
P.append(("        entry_price = self._price(st)\n",
"""        entry_price = (_sol_res / _tok_res) if (self._fr_used and _tok_res) else self._price(st)   # fullsell patch
"""))
P.append(("            sr, tr = self._reserves(st2)\n",
"""            sr, tr = self._reserves(st2)
            if att == 0 and self._fr_used:                    # fullsell patch: quote on the post-dip reserves
                sr, tr = _sol_res, _tok_res
"""))
P.append(("            time.sleep(self.gap)\n            self._blind_sell(sell_raw, ssig)                     # blindsell patch: logged + rebroadcast\n",
"""            _t_gap = time.time() + self.gap                    # fullsell patch: same send time as before (GAP_DELAY_S)
            if os.environ.get("FULLSELL", "1") != "0":
                time.sleep(max(0.0, _t_gap - float(os.environ.get("FULLSELL_READ_S", "0.12")) - time.time()))
                _have = self._toks_now(mint)
                if _have > bmo:                                # sell the whole bag, not just the pre-signed min_out
                    _fix = S.sell_ixs(st2, self.me, _have, 1, self.cu)
                    if self.nojito:
                        _fix = _fix + [self._nj_tip(pool + "f%d" % att)]
                    sell_raw, ssig = self._bs(_fix)
                    print("[fullsell] %s selling all %d tokens (pre-signed min_out %d, x%.2f)"
                          % (pool[:8], _have, bmo, _have / bmo if bmo else 0), flush=True)
                elif _have <= 0:
                    print("[fullsell] %s buy not seen yet at the sell mark: pre-signed min_out sell" % pool[:8], flush=True)
            time.sleep(max(0.0, _t_gap - time.time()))
            self._blind_sell(sell_raw, ssig)                     # blindsell patch: logged + rebroadcast
"""))
P.append(("    def _toks(self, mint):\n",
"""    def _toks_now(self, mint):
        \"\"\"fullsell patch: our token balance at PROCESSED commitment (0 if not seen / error).\"\"\"
        try:
            r = S.rpc("getTokenAccountsByOwner", [self.me, {"mint": mint},
                                                  {"encoding": "jsonParsed", "commitment": "processed"}]) or {}
            return sum(int(((((a.get("account") or {}).get("data") or {}).get("parsed") or {}).get("info") or {})
                           .get("tokenAmount", {}).get("amount") or 0) for a in (r.get("value") or []))
        except Exception as e:
            print("[fullsell] balance read failed %r" % (e,), flush=True)
            return 0

    def _toks(self, mint):
"""))
R = []
R.append(("            _dwrite(dict(f, kind=\"dip\"))\n",
"""            _dwrite(dict(f, kind="dip"))
            if executor is not None:                          # fullsell patch: post-dip reserves -> the executor's quote
                try:
                    import probe as _fsp, time as _fst
                    _fsp.FIRE_RES[f["pool"]] = (f["sol"], f["tok"], _fst.time())
                except Exception as _fse:
                    print("[fullsell] reserves hand-off failed %r" % (_fse,), flush=True)
"""))
R.append(("                f[\"size_lamports\"] / 1e9, f[\"entry_slot\"], f[\"exit_slot\"]), flush=True)\n",
"""                min(f["size_lamports"], int(float(os.environ.get("DIP_MAX_SOL", "0") or 0) * 1e9) or f["size_lamports"]) / 1e9,
                f["entry_slot"], f["exit_slot"]), flush=True)     # fullsell patch: size actually traded (DIP_MAX_SOL cap)
"""))
ok1 = patch(sys.argv[1], "fullsell patch", P)
ok2 = patch(sys.argv[2], "fullsell patch", R) if ok1 else False
print("FULLSELL OK" if (ok1 and ok2) else "FULLSELL NOT COMPLETE (see above)")
PYEOF
