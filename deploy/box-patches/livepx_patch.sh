#!/bin/sh
# livepx_patch.sh (12-11, Jerome: "the sol price should be pulled so that it's updated as sol price moves").
# For /root/ls/prev2/run_localshred.py after async_trade_patch.sh: MAX_LOSS_USD is converted to SOL with the LIVE
# SOL/USD price from the executor (probe.py _sol_usd: Coinbase -> Binance, cached 60 s, warmed every 30 s), re-read
# before every max-loss check, so the USD limit follows SOL. SOL_USD in the env is only a fallback (no longer required).
# Idempotent, keeps a backup, aborts without writing on a missing/duplicate anchor, restores the backup if it won't compile.
F="${1:-/root/ls/prev2/run_localshred.py}"
PY="${PYBIN:-/root/sv/bin/python}"
"$PY" - "$F" <<'END'
import sys, shutil, time, py_compile
f = sys.argv[1]
s = open(f).read()
if "_async_px" in s:
    print("already patched, nothing to do"); sys.exit(0)
if "class _AsyncTrade" not in s:
    print("ABORT: async_trade_patch.sh is not applied to %s, file untouched" % f); sys.exit(1)
L = s.split("\n")
def one(pred, what, start=0):
    h = [i for i in range(start, len(L)) if pred(L[i])]
    if len(h) != 1:
        print("ABORT: anchor '%s' matched %d times, file untouched" % (what, len(h))); sys.exit(1)
    return h[0]
c = one(lambda l: l.strip() == "class _AsyncTrade:", "class _AsyncTrade")
px = one(lambda l: l.strip() == 'self.px = float(os.environ.get("SOL_USD", "0") or 0)', "self.px = SOL_USD env")
nw = one(lambda l: l.strip() == "now = self.ex._bal()", "now = self.ex._bal()")
ga = [i for i in range(c, len(L)) if L[i].strip() == "def __getattr__(self, k):"]
if not ga:
    print("ABORT: no __getattr__ after class _AsyncTrade, file untouched"); sys.exit(1)
ga = ga[0]
ind = lambda i: L[i][:len(L[i]) - len(L[i].lstrip())]
L[px] = ind(px) + "self.px = _async_px(ex)                                  # livepx patch: live SOL/USD, env fallback"
L[nw] = ind(nw) + "now = self.ex._bal(); self._reprice()                     # livepx patch: limit follows SOL"
meth = ['def _reprice(self):',
        '    """livepx patch: re-read the live SOL price before each max-loss check so the USD limit follows SOL."""',
        '    p = _async_px(self.ex)',
        '    if p > 0 and self.ml_usd > 0:',
        '        self.px, self.lim = p, int(self.ml_usd / p * 1e9)']
L[ga:ga] = [ind(ga) + m for m in meth]
fn = ['def _async_px(ex):',
      '    """livepx patch (12-11): live SOL/USD from the executor (Coinbase/Binance, cached 60 s); SOL_USD env if that fails."""',
      '    try:',
      '        v = float(ex._sol_usd() or 0)',
      '    except Exception:',
      '        v = 0.0',
      '    return v if v > 0 else float(os.environ.get("SOL_USD", "0") or 0)']
L[c:c] = [ind(c) + m for m in fn]
out = "\n".join(L)
bak = f + ".bak-livepx-" + time.strftime("%Y%m%d%H%M%S")
shutil.copy2(f, bak)
open(f, "w").write(out)
try:
    py_compile.compile(f, doraise=True)
except Exception as ex:
    shutil.copy2(bak, f); print("ABORT: compile failed (%s), restored the backup" % ex); sys.exit(1)
print("patched %s (backup %s): MAX_LOSS_USD now uses the live SOL price" % (f, bak))
END
