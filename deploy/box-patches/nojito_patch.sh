#!/bin/sh
# nojito_patch.sh (12-10, Jerome: "kill Jito", "use helius send and the fast helius send"): the box executor
# /root/ls/probe.py stops using Jito. Every buy and sell is signed once and the SAME tx is sent to
#   - Helius staked sendTransaction (mainnet.helius-rpc.com, main key, no tip, priority fee only) and
#   - Helius Sender SWQoS-only (beta.helius-rpc.com/fast?swqos_only=true, 5,000-lamport tip to a Sender tip account),
# so it lands at most once and pays at most the 0.000005 SOL tip. Nothing goes to Jito (no tip ix, no bundle).
# Key: HELIUS_MAIN_KEY if set, else the api-key in the executor's own RPC url (sandwich RPC from ~/.shredenv);
# the executor refuses to start without one (fail closed).
# Also (12-10): DIP_MAX_TRADES (stop trading after N filled trades) and DIP_MAX_LOSS_SOL (stop once the summed
# wallet delta of filled trades is down this much), and one JSON row per trade/drop in $NOJITO_LOG
# (default /root/ls/prev2/nojito-trades.jsonl): quote, min_out, tokens received, slippage used vs SLIP_BPS,
# attempts, drop reason, wallet delta, hold, send->land -> slipcal.py calibrates SLIP_BPS from it.
# NOJITO=0 at launch restores the old Jito path (tip + bundle). Idempotent, anchored (every anchor must match
# exactly once or nothing is written), backs up, byte-compiles, restores on a compile error.
# Usage: sh nojito_patch.sh /root/ls/probe.py
set -e
PROBE="${1:-/root/ls/probe.py}"
PY="${PY:-$HOME/sv/bin/python}"
[ -x "$PY" ] || PY=python3
"$PY" - "$PROBE" <<'PYEOF'
import py_compile, shutil, sys, time

path = sys.argv[1]
marker = "nojito patch"
src = open(path).read()
if marker in src:
    print("%s: already patched (%s), skipping" % (path, marker))
    sys.exit(0)

R = []   # (old, new) exact replacements, each old must occur exactly once

R.append(("import jitosend as JS\n",
"""import jitosend as JS
import hashlib as _nj_hashlib                             # nojito patch (12-10): Helius staked + Sender SWQoS only
from solders.pubkey import Pubkey as _NjPk
from solders.system_program import TransferParams as _NjTP, transfer as _nj_transfer

# Helius Sender tip accounts (docs, 12-06; same list as tradingbot/creation_probe.py)
_NJ_SENDER_TIPS = ["4ACfpUFoaSD9bfPdeu6DBt89gB6ENTeHBXCAi87NhDEE", "D2L6yPZ2FmmmTKPgzaMKdhu6EWZcTpLy1Vhx8uvZe7NZ",
                   "9bnz4RShgq1hAnLnZbP8kbgBg1kEmcJBYQq3gQbmnSta", "5VY91ws6B2hMmBFRsXkoAAdsPHBJwRfBht4DXox3xkwn",
                   "2nyhqdwKcJZR2vcqCyrYsaPVdAnFoJjiksCXJ7hfEYgD", "2q5pghRs6arqVjRvT5gfgWfWcHWmw1ZuCzphgd5KfWGJ",
                   "wyvPkWjVZz1M8fHQnMMCDTQDbkManefNNhweYk5WkcF", "3KCKozbAaF75qEU33jtzozcJ29yJuaLJTy2jFdzUY8bT",
                   "4vieeGHPYPG2MmyPRcYjdiDmmhN3ww7hsFNap8pVN3Ey", "4TQLFNWK8AovT1gFvda5jfw2oJeRMKEmw7aH6MGBJ3or"]
"""))

R.append(("        self.bh = {\"v\": S.blockhash()}\n",
"""        self.bh = {"v": S.blockhash()}
        self.nojito = os.environ.get("NOJITO", "1") != "0"           # nojito patch: default ON
        self.n_trades, self.net_lam = 0, 0
        self.max_trades = int(os.environ.get("DIP_MAX_TRADES", "0") or 0)
        self.max_loss_lam = int(float(os.environ.get("DIP_MAX_LOSS_SOL", "0") or 0) * 1e9)
        self.nj_log = os.environ.get("NOJITO_LOG", "/root/ls/prev2/nojito-trades.jsonl")
        if self.nojito:
            _k = os.environ.get("HELIUS_MAIN_KEY")             # else the key inside the executor's own RPC url
            if not _k:
                import urllib.parse as _njup
                _k = (_njup.parse_qs(_njup.urlparse(str(getattr(S, "RPC", "") or "")).query).get("api-key") or [None])[0]
            if not _k:
                raise RuntimeError("NOJITO: no Helius key (HELIUS_MAIN_KEY or api-key= in RPC); not starting")
            self.staked_url = "https://mainnet.helius-rpc.com/?api-key=" + _k
            self.swqos_url = "https://beta.helius-rpc.com/fast?api-key=%s&swqos_only=true" % _k
            self.sender_tip = int(os.environ.get("SENDER_TIP_LAMPORTS", "5000"))
            print("[probe] NOJITO: buys + sells -> Helius staked RPC + Sender swqos_only (tip %d lamports), no Jito;"
                  " max trades %s, max loss %.3f SOL, log %s"
                  % (self.sender_tip, self.max_trades or "-", self.max_loss_lam / 1e9, self.nj_log), flush=True)
"""))

R.append(("""            try:
                JS.tip_ix(self.kp.pubkey())
            except Exception:
                pass
""",
"""            if not getattr(self, "nojito", False):                # nojito patch: no Jito tip to keep warm
                try:
                    JS.tip_ix(self.kp.pubkey())
                except Exception:
                    pass
"""))

R.append(("    def _blind_sell(self, raw, sig):\n",
"""    def _nj_tip(self, seed):
        \"\"\"nojito patch: 5,000-lamport transfer to a Helius Sender tip account (Sender SWQoS-only needs a tip).\"\"\"
        to = _NJ_SENDER_TIPS[int(_nj_hashlib.sha1(seed.encode()).hexdigest(), 16) % len(_NJ_SENDER_TIPS)]
        return _nj_transfer(_NjTP(from_pubkey=self.kp.pubkey(), to_pubkey=_NjPk.from_string(to), lamports=self.sender_tip))

    def _nj_post(self, url, raw, tag):
        try:
            body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "sendTransaction",
                               "params": [raw, {"encoding": "base64", "skipPreflight": True, "maxRetries": 0}]}).encode()
            r = json.load(urllib.request.urlopen(urllib.request.Request(
                url, data=body, headers={"Content-Type": "application/json"}), timeout=5))
            if "error" in r:
                print("[nojito] %s %s error: %s" % (tag, "swqos" if "fast" in url else "staked", str(r["error"])[:200]), flush=True)
        except Exception as e:
            print("[nojito] %s %s send failed: %r" % (tag, "swqos" if "fast" in url else "staked", e), flush=True)

    def _nj_send(self, raw, tag, swqos=True):
        \"\"\"nojito patch: the same signed tx to staked RPC (+ Sender SWQoS when it carries the tip), in parallel,
        without waiting for the replies (send first, nothing on the buy's path).\"\"\"
        for url in [self.staked_url] + ([self.swqos_url] if swqos else []):
            threading.Thread(target=self._nj_post, args=(url, raw, tag), daemon=True).start()

    def _nj_received(self, sig, mint):
        \"\"\"Tokens our buy tx actually received (post - pre token balance of our wallet for the mint). None if unknown.\"\"\"
        for _ in range(4):
            tx = S.rpc("getTransaction", [sig, {"encoding": "json", "maxSupportedTransactionVersion": 0,
                                                "commitment": "confirmed"}])
            if tx and tx.get("meta"):
                m = tx["meta"]
                def amt(rows):
                    return sum(int((r.get("uiTokenAmount") or {}).get("amount") or 0) for r in (rows or [])
                               if r.get("mint") == mint and r.get("owner") == self.me)
                return amt(m.get("postTokenBalances")) - amt(m.get("preTokenBalances"))
            time.sleep(0.5)
        return None

    def _nj_row(self, row):
        try:
            row["ts"] = time.time()
            with open(self.nj_log, "a") as fh:
                fh.write(json.dumps(row) + "\\n")
        except Exception as e:
            print("[nojito] log write failed: %r" % (e,), flush=True)

    def _blind_sell(self, raw, sig):
"""))

R.append(("        r0 = self._raw_rpc(\"sendTransaction\", [raw, opts])\n",
"""        r0 = self._raw_rpc("sendTransaction", [raw, opts])
        if getattr(self, "nojito", False):                    # nojito patch: also staked + Sender SWQoS (tip in tx)
            self._nj_send(raw, "sell")
"""))

R.append(("""                self._raw_rpc("sendTransaction", [raw, opts])
                n += 1
""",
"""                self._raw_rpc("sendTransaction", [raw, opts])
                if getattr(self, "nojito", False):
                    self._nj_send(raw, "sell-resend")
                n += 1
"""))

R.append(("""            self._submit(rr, True)
            time.sleep(1.0)
            return rsig
""",
"""            self._submit(rr, True)
            if getattr(self, "nojito", False):                # nojito patch: remainder via staked too (no tip, no swqos)
                self._nj_send(rr, "remainder", swqos=False)
            time.sleep(1.0)
            return rsig
"""))

R.append(("        t_enter = time.time()                                 # pre-warm patch: full pre-send time\n",
"""        if self.max_trades and self.n_trades >= self.max_trades:     # nojito patch: run limits
            print("[probe] skip %s: DIP_MAX_TRADES %d reached" % (pool[:12], self.max_trades), flush=True)
            return None
        if self.max_loss_lam and -self.net_lam >= self.max_loss_lam:
            print("[probe] skip %s: DIP_MAX_LOSS_SOL reached (net %.4f SOL)" % (pool[:12], self.net_lam / 1e9), flush=True)
            return None
        t_enter = time.time()                                 # pre-warm patch: full pre-send time
"""))

R.append(("            sell_raw, ssig = self._bs(S.sell_ixs(st2, self.me, bmo, 1, self.cu))\n"
          "            buy_raw, bsig = self._bs(S.buy_ixs(st2, self.me, lam, bmo, self.cu + att) + [JS.tip_ix(self.kp.pubkey())])\n",
"""            self._nj_q = (exp, bmo, att)                          # nojito patch: quote of the latest attempt
            if self.nojito:
                sell_raw, ssig = self._bs(S.sell_ixs(st2, self.me, bmo, 1, self.cu) + [self._nj_tip(pool + "s%d" % att)])
                buy_raw, bsig = self._bs(S.buy_ixs(st2, self.me, lam, bmo, self.cu + att) + [self._nj_tip(pool + "b%d" % att)])
            else:
                sell_raw, ssig = self._bs(S.sell_ixs(st2, self.me, bmo, 1, self.cu))
                buy_raw, bsig = self._bs(S.buy_ixs(st2, self.me, lam, bmo, self.cu + att) + [JS.tip_ix(self.kp.pubkey())])
"""))

R.append(("            JS.send_bundle(buy_raw)                                # send first: no RPC round trip before the buy\n",
"""            if self.nojito:
                self._nj_send(buy_raw, "buy")                      # nojito patch: staked + Sender SWQoS, no Jito
            else:
                JS.send_bundle(buy_raw)                                # send first: no RPC round trip before the buy
"""))

R.append(("""            print("[probe] buy dropped %s  sim: %s" % (pool[:12], self._sim_err(buy_raw)), flush=True)
            return None
""",
"""            _why = self._sim_err(buy_raw)
            print("[probe] buy dropped %s  sim: %s" % (pool[:12], _why), flush=True)
            _q = getattr(self, "_nj_q", (None, None, None))
            self._nj_row({"pool": pool, "sig_slot": sig_slot, "send_slot": send_slot, "landed": False, "why": _why[:300],
                          "slippage_err": ("lippage" in _why or "6004" in _why or "ExceededSlippage" in _why),
                          "slip_bps": self.slip, "attempts": self.bretr + 1, "lam": lam, "exp": _q[0], "min_out": _q[1],
                          "sol_res": _sol_res, "send": "nojito" if self.nojito else "jito"})
            return None
"""))

R.append(("        bal1 = self._bal()\n",
"""        bal1 = self._bal()
        self.n_trades += 1                                    # nojito patch: run limits + per-trade row
        self.net_lam += bal1 - bal0
"""))

R.append(("""        return {"entry_fill": entry_price, "exit_fill": exit_price, "cost": cost,\n""",
"""        try:
            _q = getattr(self, "_nj_q", (None, None, None))
            _rcv = self._nj_received(buy_sig, mint) if buy_sig else None
            self._nj_row({"pool": pool, "sig_slot": sig_slot, "send_slot": send_slot, "landed": True,
                          "buy_slot": bslot, "sig_to_buy": sig_to_buy, "land_slots": land_slots, "hold_slots": hold_slots,
                          "slip_bps": self.slip, "attempt": _q[2], "lam": lam, "exp": _q[0], "min_out": _q[1],
                          "received": _rcv,
                          "slip_used": (1.0 - _rcv / _q[0]) if (_rcv and _q[0]) else None,
                          "true_net": true_net, "gross": gross, "cost": cost, "bal_delta_lam": bal1 - bal0,
                          "n_trades": self.n_trades, "net_sol_run": self.net_lam / 1e9, "exit_path": _exit_path,
                          "buy_pos": buy_pos, "sol_res": _sol_res, "send": "nojito" if self.nojito else "jito"})
            print("[nojito] trade #%d %s  net %+.2f%%  wallet %+.5f SOL  run %+.4f SOL  slip used %s / %d bps"
                  % (self.n_trades, pool[:8], 100 * true_net, (bal1 - bal0) / 1e9, self.net_lam / 1e9,
                     ("%.0f" % (1e4 * (1.0 - _rcv / _q[0]))) if (_rcv and _q[0]) else "?", self.slip), flush=True)
        except Exception as e:
            print("[nojito] trade row failed: %r" % (e,), flush=True)
        return {"entry_fill": entry_price, "exit_fill": exit_price, "cost": cost,
"""))

bad = [(i, src.count(o)) for i, (o, _) in enumerate(R) if src.count(o) != 1]
if bad:
    sys.exit("%s: anchors not found exactly once %s (index, count); nothing written" % (path, bad))
out = src
for o, n in R:
    out = out.replace(o, n)
bak = "%s.bak-nojito-%s" % (path, time.strftime("%Y%m%d%H%M%S"))
shutil.copy2(path, bak)
open(path, "w").write(out)
try:
    py_compile.compile(path, doraise=True)
except py_compile.PyCompileError as e:
    shutil.copy2(bak, path)
    sys.exit("%s: compile failed, restored from %s: %s" % (path, bak, e))
print("%s: patched, %d edits (backup %s)" % (path, len(R), bak))
PYEOF
