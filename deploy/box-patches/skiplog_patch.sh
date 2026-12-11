#!/bin/sh
# skiplog_patch.sh (12-11, Jerome: "log every skipped candidate right now"). MEASURE ONLY: never changes a fire,
# a skip or a trade. The dip trigger (/root/ls/prev2/dip_trigger.py) gets one JSON line per candidate push in
# DIP_SKIP_LOG (default /root/ls/prev2/dip-skips.jsonl):
#   torn / pull_k  k = sol x tok moved > k_tol vs the previous slot end (checked BEFORE the band, so any push)
#   below_lo       clean push down >= DIP_SKIP_MIN (0.10) but under --dip-lo
#   above_hi / pull / artifact / min_sol   in-band skips;  fire = the fires themselves (baseline)
# fields: t, reason, pool, slot, prev_slot, move (price vs previous slot end), dsol, dtok (vault change), dk, sol, act10.
# The only code moved is the pure price-move line (now computed before the k check). Logging errors are swallowed.
# Usage: sh skiplog_patch.sh /root/ls/prev2/dip_trigger.py      (then restart the runner; summary: skipsum.py)
TRIG="${1:-/root/ls/prev2/dip_trigger.py}"
PY="${PY:-$HOME/sv/bin/python}"
[ -x "$PY" ] || PY=python3
"$PY" - "$TRIG" <<'PYEOF'
import py_compile, shutil, sys, time
path = sys.argv[1]
MARK = "skiplog patch"
R = [
("""        if abs(k1 / k0 - 1.0) > self.k_tol:
            if sol <= self.pull_frac * ps:
                self.stats["skip_pull"] += 1
            else:
                self.stats["skip_torn"] += 1
            return None
        move = (sol / tok) / (ps / pt) - 1.0
""",
"""        move = (sol / tok) / (ps / pt) - 1.0              # skiplog patch: computed first (pure), logged below
        if abs(k1 / k0 - 1.0) > self.k_tol:
            if sol <= self.pull_frac * ps:
                self.stats["skip_pull"] += 1
                self._skiplog("pull_k", pool, slot, sol, tok, prev, move)
            else:
                self.stats["skip_torn"] += 1
                self._skiplog("torn", pool, slot, sol, tok, prev, move)
            return None
"""),
("""        else:
            return None
        if -move >= self.hi:
            return None
        if sol <= self.pull_frac * ps:
            self.stats["skip_pull"] += 1
            return None
        if tok < self.artifact_frac * pt:
            self.stats["skip_artifact"] += 1
            return None
        if sol < self.min_sol:
            self.stats["skip_min_sol"] += 1
            return None
""",
"""        else:
            if -move >= _SKIP_MIN:
                self._skiplog("below_lo", pool, slot, sol, tok, prev, move)
            return None
        if -move >= self.hi:
            self._skiplog("above_hi", pool, slot, sol, tok, prev, move)
            return None
        if sol <= self.pull_frac * ps:
            self.stats["skip_pull"] += 1
            self._skiplog("pull", pool, slot, sol, tok, prev, move)
            return None
        if tok < self.artifact_frac * pt:
            self.stats["skip_artifact"] += 1
            self._skiplog("artifact", pool, slot, sol, tok, prev, move)
            return None
        if sol < self.min_sol:
            self.stats["skip_min_sol"] += 1
            self._skiplog("min_sol", pool, slot, sol, tok, prev, move)
            return None
        self._skiplog("fire", pool, slot, sol, tok, prev, move)
"""),
("""    # -- mid-to-mid result per fire ---""",
"""    def _skiplog(self, reason, pool, slot, sol, tok, prev, move):
        \"\"\"skiplog patch: one JSON line per candidate push (measure only, never raises).\"\"\"
        try:
            import json as _j, os as _o, time as _t
            ps, pt = prev[1], prev[2]
            rec = {"t": round(_t.time(), 3), "reason": reason, "pool": pool, "slot": slot, "prev_slot": prev[0],
                   "move": round(move, 5), "dsol": round(sol / ps - 1.0, 5), "dtok": round(tok / pt - 1.0, 5),
                   "dk": round(sol * tok / (ps * pt) - 1.0, 5), "sol": round(sol / 1e9, 3),
                   "act10": self.activity(pool, slot).get("act10")}
            with open(_o.environ.get("DIP_SKIP_LOG", "/root/ls/prev2/dip-skips.jsonl"), "a") as fh:
                fh.write(_j.dumps(rec) + "\\n")
        except Exception:
            pass

    # -- mid-to-mid result per fire ---"""),
("""ACT_KS = (5, 10, 20)
""",
"""ACT_KS = (5, 10, 20)
import os as _skos
_SKIP_MIN = float(_skos.environ.get("DIP_SKIP_MIN", "0.10"))   # skiplog patch: log clean drops >= this below --dip-lo
"""),
]
src = open(path).read()
if MARK in src:
    print("%s: already patched (%s), skipping" % (path, MARK)); print("SKIPLOG OK"); sys.exit(0)
for old, _ in R:
    c = src.count(old)
    if c != 1:
        print("ABORT %s: anchor found %d times (need 1), file untouched:\n  %r" % (path, c, old[:120])); sys.exit(1)
out = src
for old, new in R:
    out = out.replace(old, new, 1)
bak = path + ".bak-skiplog-" + time.strftime("%Y%m%d%H%M%S")
shutil.copy2(path, bak)
open(path, "w").write(out)
try:
    py_compile.compile(path, doraise=True)
except Exception as e:
    shutil.copy2(bak, path); print("ABORT %s: compile failed (%s), backup restored" % (path, e)); sys.exit(1)
print("patched %s (backup %s)" % (path, bak)); print("SKIPLOG OK")
PYEOF
