#!/bin/sh
# sellguard_patch.sh (12-15, Jerome: "yes, but every 50ms"; goal = sell lands in slot 2, at the latest the front of
# slot 3, every time). Trade #45 (Cp67s2zf, -100.75%): buy landed 074, the full-balance sell was sent ~074-075, sat
# unlanded through 076-078 (the blind resend stops after 0.8 s at a fixed fee), the pool was pulled at 078 and the sell
# landed at 079 into an empty pool. Trade #9 (GciA1jsY) had the same hold-5 pattern.
# What this adds (probe.py only, after fullsell_patch.sh + latebuy_patch.sh); the gap-mark sell itself is unchanged:
#  1. Slot backstop: while waiting for the fullsell read and the GAP_DELAY_S mark, read the processed slot every 50 ms; once it reaches
#     send_slot + 1 + SG_DEADLINE_SLOTS (default 2 = expected buy slot + 2) the sell goes at once.
#  2. After the sell is sent: until our token balance (processed) reads 0 or SG_MAX_S (3 s) passes,
#     - resend the newest signed sell every SG_STEP_S (0.05 s) to Helius staked + Sender swqos, and every
#       SG_RPC_EVERY-th tick (4 = 200 ms) to the executor RPC (keeps Helius main-key traffic ~35 req/s);
#     - once the slot is >= first send slot + SG_FRESH_AFTER (default 1), sign a FRESH full-balance sell each new slot
#       with the priority fee x SG_FEE_MULT (2), capped at SG_CU_MAX (default 8 x the normal fee), and switch to it.
#     Balance + slot come from one getTokenAccountsByOwner (processed) every 100 ms on a side thread.
#  3. Trade row gets sg_* fields: sell send slot, fresh resells, sends, last fee, slot when the balance read 0, early.
# Cost: a fresh resell that loses to an earlier copy fails (~0.0003 SOL fee); with SG_FRESH_AFTER 1 that can happen on
# normal trades whose sell lands in the next slot but isn't read as 0 yet. SG_FRESH_AFTER=2 avoids that, later help.
# SELLGUARD=0 at launch turns the whole patch off. Idempotent, anchored (abort without writing on a missing/duplicate
# anchor), backs up, byte-compiles, restores on a compile error.
# Usage: sh sellguard_patch.sh /root/ls/probe.py
PROBE="${1:-/root/ls/probe.py}"
PY="${PY:-$HOME/sv/bin/python}"
[ -x "$PY" ] || PY=python3
"$PY" - "$PROBE" <<'PYEOF'
import py_compile, shutil, sys, time
path = sys.argv[1]
marker = "sellguard patch"
src = open(path).read()
if marker in src:
    print("%s: already patched (%s), skipping" % (path, marker)); sys.exit(0)
for need in ("fullsell patch", "latebuy patch"):
    if need not in src:
        sys.exit("ABORT %s: %s not applied, file untouched" % (path, need))
R = []
# reset per-trade info at the gap mark
R.append(("            self._nj_late = False                              # latebuy patch\n",
"""            self._nj_late = False                              # latebuy patch
            self._sg_info = {}                                 # sellguard patch
"""))
# slot backstop also on the fullsell pre-read wait (the read happens FULLSELL_READ_S before the mark)
R.append(("""                time.sleep(max(0.0, _t_gap - float(os.environ.get("FULLSELL_READ_S", "0.12")) - time.time()))
""",
"""                self._sg_wait(_t_gap - float(os.environ.get("FULLSELL_READ_S", "0.12")), locals().get("send_slot"))  # sellguard patch
"""))
# slot backstop on the gap wait + guard after the send
R.append(("""            time.sleep(max(0.0, _t_gap - time.time()))
            self._blind_sell(sell_raw, ssig)""",
"""            self._sg_wait(_t_gap, locals().get("send_slot"))  # sellguard patch: gap mark or slot deadline
            self._blind_sell(sell_raw, ssig)"""))
# guard right after the blind sell line (anchored on the line's end so a trailing comment is kept)
R.append(("""    def _toks_now(self, mint):
""",
"""    def _sg_read(self, mint):
        \"\"\"sellguard patch: (token balance, slot) at processed commitment in one call; (None, None) on error.\"\"\"
        try:
            r = S.rpc("getTokenAccountsByOwner", [self.me, {"mint": mint},
                                                  {"encoding": "jsonParsed", "commitment": "processed"}]) or {}
            have = sum(int(((((((a.get("account") or {}).get("data") or {}).get("parsed") or {}).get("info") or {})
                             .get("tokenAmount") or {}).get("amount") or 0)) for a in (r.get("value") or []))
            return have, (r.get("context") or {}).get("slot")
        except Exception:
            return None, None

    def _sg_wait(self, t_gap, send_slot):
        \"\"\"sellguard patch: sleep to the GAP_DELAY_S mark, but go at once when the slot hits the deadline.\"\"\"
        dl = int(os.environ.get("SG_DEADLINE_SLOTS", "2"))
        info = getattr(self, "_sg_info", None)
        if info is None:
            info = self._sg_info = {}
        while True:
            if info.get("sg_early"):
                return
            left = t_gap - time.time()
            if left <= 0:
                return
            if os.environ.get("SELLGUARD", "1") != "0" and send_slot and dl > 0:
                try:
                    sl = S.rpc("getSlot", [{"commitment": "processed"}])
                except Exception:
                    sl = None
                if isinstance(sl, int) and sl >= send_slot + 1 + dl:
                    info["sg_early"] = True
                    info["sg_early_slot"] = sl
                    print("[sellguard] slot %d = buy+%d before the gap mark: selling now (%.2f s early)"
                          % (sl, sl - send_slot - 1, left), flush=True)
                    return
            time.sleep(min(0.05, max(0.0, left)))

    def _sg_guard(self, pool, mint, st2, raw):
        \"\"\"sellguard patch: keep the sell going until our balance reads 0 (resend every 50 ms, fresh full-balance
        sell at a doubled fee each new slot), max SG_MAX_S. Blocks the trade path like the old wait did.\"\"\"
        info = getattr(self, "_sg_info", None)
        if info is None:
            info = self._sg_info = {}
        if os.environ.get("SELLGUARD", "1") == "0":
            return
        step = max(0.02, float(os.environ.get("SG_STEP_S", "0.05")))
        maxs = float(os.environ.get("SG_MAX_S", "3.0"))
        mult = float(os.environ.get("SG_FEE_MULT", "2"))
        cap = int(float(os.environ.get("SG_CU_MAX", "0")) or max(1, self.cu) * 8)
        rpc_every = max(1, int(os.environ.get("SG_RPC_EVERY", "4")))
        fresh_after = int(os.environ.get("SG_FRESH_AFTER", "1"))
        opts = {"encoding": "base64", "skipPreflight": True, "maxRetries": 0}
        t0 = time.time()
        st = {"have": None, "slot": None, "stop": False}

        def poll():
            while not st["stop"] and time.time() - t0 < maxs + 0.5:
                h, sl = self._sg_read(mint)
                if sl:
                    st["slot"] = sl
                if h is not None:
                    st["have"] = h
                    if h <= 0:
                        st["stop"] = True
                        info["sg_zero_slot"] = sl
                        return
                time.sleep(0.1)
        threading.Thread(target=poll, daemon=True).start()
        cur, cu, last, first, n, fresh = raw, self.cu, None, None, 0, 0
        while not st["stop"] and time.time() - t0 < maxs:
            sl = st["slot"]
            if sl and first is None:
                first = last = sl
                info["sg_send_slot"] = sl
            elif sl and last is not None and sl > last:
                last = sl
                if sl >= first + fresh_after and st["have"]:
                    cu = min(int(cu * mult) + 1, cap)
                    try:
                        ix = S.sell_ixs(st2, self.me, st["have"], 1, cu)
                        if self.nojito:
                            ix = ix + [self._nj_tip(pool + "g%d" % fresh)]
                        cur, _csig = self._bs(ix)
                        fresh += 1
                        print("[sellguard] %s slot %d (send+%d): fresh sell of %d tokens at fee %d"
                              % (pool[:8], sl, sl - first, st["have"], cu), flush=True)
                    except Exception as e:
                        print("[sellguard] %s fresh sell sign failed: %r" % (pool[:8], e), flush=True)
            if self.nojito:
                self._nj_send(cur, "sg")
            if n % rpc_every == 0:
                threading.Thread(target=self._raw_rpc, args=("sendTransaction", [cur, opts]), daemon=True).start()
            n += 1
            time.sleep(step)
        done = st["stop"]
        st["stop"] = True
        info.update({"sg_sends": n, "sg_fresh": fresh, "sg_cu_last": cu, "sg_left": st["have"],
                     "sg_secs": round(time.time() - t0, 3)})
        print("[sellguard] %s %s after %.2f s: %d sends, %d fresh, sent slot %s, balance 0 at slot %s"
              % (pool[:8], "sold" if done else "GAVE UP (tokens %s)" % st["have"], time.time() - t0, n, fresh,
                 info.get("sg_send_slot"), info.get("sg_zero_slot")), flush=True)

    def _toks_now(self, mint):
"""))
R.append(("""            if getattr(self, "_nj_late", False):               # latebuy patch: tag the trade
""",
"""            for _k, _v in (getattr(self, "_sg_info", None) or {}).items():   # sellguard patch: sg_* fields
                row[_k] = _v
            self._sg_info = {}
            if getattr(self, "_nj_late", False):               # latebuy patch: tag the trade
"""))
bad = [(i, src.count(o)) for i, (o, _) in enumerate(R) if src.count(o) != 1]
if bad:
    sys.exit("ABORT %s: anchors not found exactly once %s (index, count); file untouched" % (path, bad))
out = src
for o, n in R:
    out = out.replace(o, n)
# guard call: the line after the blind sell keeps whatever comment it had
lines = out.split("\n")
idx = [i for i, l in enumerate(lines) if l.strip().startswith("self._blind_sell(sell_raw, ssig)")
       and i > 0 and "_sg_wait(" in lines[i - 1]]
if len(idx) != 1:
    sys.exit("ABORT %s: blind sell after _sg_wait found %d times; file untouched" % (path, len(idx)))
ind = lines[idx[0]][:len(lines[idx[0]]) - len(lines[idx[0]].lstrip())]
lines.insert(idx[0] + 1, ind + "self._sg_guard(pool, mint, st2, sell_raw)          # sellguard patch: until sold")
out = "\n".join(lines)
if "import threading" not in out and not any(l.startswith("import") and "threading" in l for l in out.split("\n")):
    out = "import threading  # sellguard patch\n" + out
bak = "%s.bak-sellguard-%s" % (path, time.strftime("%Y%m%d%H%M%S"))
shutil.copy2(path, bak)
open(path, "w").write(out)
try:
    py_compile.compile(path, doraise=True)
except Exception as e:
    shutil.copy2(bak, path); sys.exit("ABORT %s: compile failed (%s), backup restored" % (path, e))
print("patched %s (backup %s)\nSELLGUARD OK" % (path, bak))
PYEOF
