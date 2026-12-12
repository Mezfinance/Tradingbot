#!/bin/sh
# latebuy_patch.sh (12-12, Jerome: "that's a genius idea"). Run 7 trade #16 (2T1Jm23a, -100%): the buy landed 4 slots
# after the send, so at the GAP_DELAY_S sell mark the fullsell balance read saw 0 tokens, the pre-signed sell had nothing
# to sell, and the whole bag was left to the slow remainder sell, which sold into a dead pool for ~0.
# Fix (probe.py only, after fullsell_patch.sh): when the sell-mark read sees 0 tokens, poll our balance (processed) every
# 50 ms for up to LATEBUY_WAIT_S (default 3.5 s ~ 8 slots); as soon as the buy shows, sign a sell for the WHOLE balance
# and send it at once on the normal sell route (blind sell + resend, staked + Sender swqos). If nothing shows by then,
# the old behaviour (pre-signed sell, then remainder) is kept. Normal trades (tokens seen at the mark) are unchanged and
# the gap is unchanged. The trade row gets late_buy: true and exit_path 'late_buy' (unless the remainder path still sold).
# LATEBUY=0 at launch turns it off. Idempotent, anchored (abort without writing on a missing/duplicate anchor), backs up,
# byte-compiles, restores on a compile error.
# Usage: sh latebuy_patch.sh /root/ls/probe.py
PROBE="${1:-/root/ls/probe.py}"
PY="${PY:-$HOME/sv/bin/python}"
[ -x "$PY" ] || PY=python3
"$PY" - "$PROBE" <<'PYEOF'
import py_compile, shutil, sys, time
path = sys.argv[1]
marker = "latebuy patch"
src = open(path).read()
if marker in src:
    print("%s: already patched (%s), skipping" % (path, marker)); sys.exit(0)
if "fullsell patch" not in src:
    sys.exit("ABORT %s: fullsell patch not applied, file untouched" % path)
R = []
R.append(("            _t_gap = time.time() + self.gap                    # fullsell patch: same send time as before (GAP_DELAY_S)\n",
"""            _t_gap = time.time() + self.gap                    # fullsell patch: same send time as before (GAP_DELAY_S)
            self._nj_late = False                              # latebuy patch
"""))
R.append(("""                elif _have <= 0:
                    print("[fullsell] %s buy not seen yet at the sell mark: pre-signed min_out sell" % pool[:8], flush=True)
""",
"""                elif _have <= 0 and os.environ.get("LATEBUY", "1") != "0":   # latebuy patch: wait for the buy, then sell all
                    _t_lb0 = time.time()
                    _t_lb = _t_lb0 + float(os.environ.get("LATEBUY_WAIT_S", "3.5"))
                    while _have <= 0 and time.time() < _t_lb:
                        time.sleep(0.05)
                        _have = self._toks_now(mint)
                    if _have > 0:
                        _fix = S.sell_ixs(st2, self.me, _have, 1, self.cu)
                        if self.nojito:
                            _fix = _fix + [self._nj_tip(pool + "L%d" % att)]
                        sell_raw, ssig = self._bs(_fix)
                        self._nj_late = True
                        print("[latebuy] %s buy landed after the sell mark: selling all %d tokens now (waited %.2f s)"
                              % (pool[:8], _have, time.time() - _t_lb0), flush=True)
                    else:
                        print("[latebuy] %s no tokens after %.1f s: pre-signed min_out sell" % (pool[:8], time.time() - _t_lb0), flush=True)
                elif _have <= 0:
                    print("[fullsell] %s buy not seen yet at the sell mark: pre-signed min_out sell" % pool[:8], flush=True)
"""))
R.append(("""            row["ts"] = time.time()
""",
"""            row["ts"] = time.time()
            if getattr(self, "_nj_late", False):               # latebuy patch: tag the trade
                if row.get("landed"):
                    row["late_buy"] = True
                    if row.get("exit_path") != "remainder":
                        row["exit_path"] = "late_buy"
                self._nj_late = False
"""))
bad = [(i, src.count(o)) for i, (o, _) in enumerate(R) if src.count(o) != 1]
if bad:
    sys.exit("ABORT %s: anchors not found exactly once %s (index, count); file untouched" % (path, bad))
out = src
for o, n in R:
    out = out.replace(o, n)
bak = "%s.bak-latebuy-%s" % (path, time.strftime("%Y%m%d%H%M%S"))
shutil.copy2(path, bak)
open(path, "w").write(out)
try:
    py_compile.compile(path, doraise=True)
except Exception as e:
    shutil.copy2(bak, path); sys.exit("ABORT %s: compile failed (%s), backup restored" % (path, e))
print("patched %s (backup %s)\nLATEBUY OK" % (path, bak))
PYEOF
