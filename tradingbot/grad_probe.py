"""Graduation sniper, ARMED mode (12-16, Jerome: "let's just get there"). REAL MONEY only with --grad-fire 1 AND
env CONFIRM=1; without both it builds and signs every buy, logs how fast it would have been, and sends nothing.

Target (coordinator 12-16 after the 2,000-migration study): land FIRST behind the pump.fun migration tx in its slot C.
In the 2k data the first non-migrator tx sits directly after the migration in 55% of pools, its Jito tip has median
0 / p90 0.002 SOL and its fee p90 ~0.001 SOL. The behind-migration edge (+106% mean in the study, drift-clean
median ~0) is NOT verified on-chain yet, so runs stay tiny (GRAD_SOL, GRAD_MAX_TRADES, GRAD_MAX_LOSS_SOL).

Hooked on grad_watch.GradWatch.on_migrate (the dip runner's shred stream; see grad_probe_patch.sh). Per migration:
  1. the stream thread only queues the event; one worker thread does the rest;
  2. state from the migrate instruction alone: pool, token mint (base), WSOL quote, vaults; token program by
     matching the base vault to the pool's ATA (Token or Token-2022); reserves = the usual migration seed
     (GRAD_SEED_SOL 67.4 SOL / GRAD_SEED_TOK 2.069e8 tokens, 6 decimals) with GRAD_SLIP_BPS slippage;
  3. coin_creator = the bonding curve's creator (curve PDA ["bonding-curve", mint], byte 49..81), one processed
     getAccountInfo (the pool doesn't exist yet in slot C); its time is logged (ms_creator);
  4. one version of the buy per route, all on ONE durable nonce (advance first) so at most one lands and only its
     tip is paid: jito (sendBundle, GRAD_TIP_JITO_SOL), sender (Helius Sender, GRAD_TIP_SENDER_SOL, >= 0.001),
     staked (Helius staked sendTransaction, no tip); every version carries GRAD_PRIORITY_MICRO x GRAD_CU_LIMIT
     (the sniper's own fee, separate from the dip runner's PRIORITY_MICRO);
  5. when a version lands at slot L, sell the whole balance once the stream reaches slot L + GRAD_SELL_AFTER_SLOTS
     (default 3 = hold ~4 like the backtest), or GRAD_SELL_AFTER_SLOTS x 0.4 s after landing was seen if the stream
     stalls; a fresh sell each slot at 2x fee (cap 8x) to staked + Sender SWQoS until the balance is 0;
  6. nothing landed within GRAD_LAND_WAIT_S: advance the nonce ourselves, then sell anything that did land.
Each migration is one JSON line (kind 'gprobe'): ms seen->creator read->signed->sent, routes, landed route, d_slot,
block position behind the migration (getBlock, background), hold, true net from the wallet balance.

Separate wallet and nonce from the dip runner (GRAD_KEY default /root/grad_key.json, GRAD_NONCE_KEY default
grad_nonce.json beside this file), so the dip runner's balance stops never see sniper trades and vice versa.
Not armed (dry): an ephemeral key signs against a recent blockhash if no wallet/nonce is set up, so the timing log
works before anything is funded. Halt: touch grad.halt beside this file.

Box-flat (copied into /root/ls/prev2/ with grad_watch.py and creation_probe.py). Commands:
    python grad_probe.py keygen | nonce-create | nonce-show | nonce-close | status | selftest [POOL]
    python grad_probe.py summary [grad-probe.jsonl] [grad-events.jsonl]
"""
from __future__ import annotations

import json
import os
import queue
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
try:                                   # box-flat
    import creation_probe as cp        # type: ignore
except ImportError:                    # repo
    from tradingbot import creation_probe as cp

PUMP = "6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P"
WSOL = cp.WSOL
TOKEN, TOKEN_2022 = cp.TOKEN, cp.TOKEN_2022
JITO_TIPS = ["96gYZGLnJYVFmbjzopPSU6QiEV5fGqZNyN9nmNhvrZU5", "HFqU5x63VTqvQss8hp11i4wVV8bD44PvwucfZ2bU7gRe",
             "Cw8CFyM9FkoMi7K7Crf6HNQqf4uEMzpKw6QNghXLvLkY", "ADaUMid9yfUytqMBgopwjb2DTLSokTSzL1zt6iGPaS49",
             "DfXygSm4jCyNCybVYYK6DwvWqjKee8pbDmJGcLWNDXjh", "ADuUkR4vqLUMWXxW9gh6D6L8pMSawimctcNZ5pGwDcEt",
             "DttWaMuVvTiduZRnguLF7jNxTgiMBZ1hyAumKUiL2KRL", "3AVi9Tg9Uo68tJfuvoKvqKNWKkC5wPdSSdeBnizKZ6jT"]
SLOT_S = 0.4
_env = cp._env


# -- pure pieces --------------------------------------------------------------------------------------------------
def curve_address(mint):
    return cp.pda([b"bonding-curve", cp.key(mint)], PUMP)


def curve_creator(raw: bytes):
    """BondingCurve: disc 8, virtual_token, virtual_quote, real_token, real_quote, total_supply (u64 each), complete
    (bool, byte 48), creator (pubkey, bytes 49..81) per the pump IDL."""
    if not raw or len(raw) < 81:
        return None
    c = cp.b58encode(raw[49:81])
    return None if c == cp.NO_KEY else c


def parse_pool(raw: bytes):
    """pump_amm Pool (same offsets as tradingbot/data/pumpswap.parse_pool): base 43, quote 75, vaults 139/171,
    coin_creator 211."""
    if not raw or len(raw) < 243:
        return None
    k = lambda o: cp.b58encode(raw[o:o + 32])  # noqa: E731
    return {"base_mint": k(43), "quote_mint": k(75), "base_vault": k(139), "quote_vault": k(171),
            "coin_creator": k(211)}


def state_for(ev, glob, creator, token_prog, seed_sol, seed_tok):
    """Swap state (creation_probe/pumpswap_direct shape) for a just-migrated pool: token = base, WSOL = quote."""
    pool = {"base_mint": ev["mint"], "quote_mint": ev.get("quote_mint") or WSOL, "base_vault": ev["base_vault"],
            "quote_vault": ev["quote_vault"], "coin_creator": creator, "token_mint": ev["mint"]}
    return {"addr": ev["pool"], "pool": pool, "global": glob, "token_is_base": True,
            "base_prog": token_prog, "quote_prog": TOKEN, "token_prog": token_prog,
            "reserves": (int(seed_tok), int(seed_sol)), "pump_coin": True,
            "fee_bps": glob["lp_bps"] + glob["protocol_bps"] + glob["creator_bps"]}


# -- routes -------------------------------------------------------------------------------------------------------
def make_routes(helius_key, http, log=print):
    names = [n.strip() for n in _env("GRAD_ROUTES", "jito,sender,staked").split(",") if n.strip()]
    out = []
    for n in names:
        if n == "jito":
            base = _env("JITO_BE", "https://frankfurt.mainnet.block-engine.jito.wtf")
            base = base if base.startswith("http") else "https://" + base
            tips = cp.jito_tip_accounts(http, base) or JITO_TIPS
            out.append(cp.Route("jito", base.rstrip("/") + "/api/v1/bundles", "bundle", tips,
                                _env("GRAD_TIP_JITO_SOL", 0.002, float), http))
        elif n == "sender":
            out.append(cp.Route("sender", "https://beta.helius-rpc.com/fast?api-key=" + helius_key, "rpc",
                                cp.SENDER_TIPS, max(_env("GRAD_TIP_SENDER_SOL", 0.001, float), 0.001), http))
        elif n == "staked":
            out.append(cp.Route("staked", "https://mainnet.helius-rpc.com/?api-key=" + helius_key, "rpc", [], 0.0,
                                http))
        else:
            log("[gprobe] unknown route %r ignored" % n)
    return out


# -- the probe ----------------------------------------------------------------------------------------------------
class GradProbe:
    def __init__(self, kp, rpc_url, routes, out, fire=False, nonce_pub=None, log=print, http=None, slot_now=None,
                 sol=0.05, max_trades=3, max_loss_sol=0.05, slip_bps=1500, micro=3_000_000, cu_limit=250_000,
                 sell_after_slots=3, land_wait_s=2.0, sell_max_s=4.0, seed_sol=67.4, seed_tok=2.069e8,
                 halt_path=None, sender_swqos_url=None, clock=time.time, sleep=time.sleep):
        self.b = cp.Builder(kp, nonce_pub)
        self.rpc_url, self.routes, self.out = rpc_url, routes, out
        self.fire = bool(fire) and os.environ.get("CONFIRM") == "1"
        self.log, self.http = log, http or cp.Http()
        self.slot_now = slot_now or (lambda: None)
        self.sol, self.max_trades, self.max_loss_sol = sol, max_trades, max_loss_sol
        self.slip_bps, self.micro, self.cu_limit = slip_bps, micro, cu_limit
        self.sell_after_slots, self.land_wait_s, self.sell_max_s = sell_after_slots, land_wait_s, sell_max_s
        self.seed_sol_lam, self.seed_tok_raw = int(seed_sol * 1e9), int(seed_tok * 1e6)
        self.halt_path = halt_path or os.path.join(HERE, "grad.halt")
        self.sender_swqos_url = sender_swqos_url
        self.clock, self.sleep = clock, sleep
        self.q = queue.Queue()
        self.wlock = threading.Lock()
        self.trades = 0
        self.start_bal = None
        self._last_bal = None
        self.glob = None
        self.glob_ts = 0.0
        self.nonce_bh = None
        self.recent_bh = None          # dry mode without a nonce signs against this

    # rpc (creation_probe's methods, same Http)
    rpc = cp.CreationProbe.rpc
    account = cp.CreationProbe.account
    balance = cp.CreationProbe.balance
    latest_blockhash = cp.CreationProbe.latest_blockhash
    refresh_global = cp.CreationProbe.refresh_global
    refresh_nonce = cp.CreationProbe.refresh_nonce
    write = cp.CreationProbe.write
    _statuses = cp.CreationProbe._statuses
    _token_balance = cp.CreationProbe._token_balance
    _close_token = cp.CreationProbe._close_token

    def start(self, worker=True):
        self.refresh_global(force=True)
        if self.b.nonce_pub:
            self.refresh_nonce()
        self.recent_bh = self.latest_blockhash()
        try:
            self.start_bal = self._last_bal = self.balance()
        except Exception:
            self.start_bal = self._last_bal = 0
        for r in self.routes:
            r.warm()
        threading.Thread(target=self._keepwarm, daemon=True, name="gprobe-warm").start()
        if worker:
            threading.Thread(target=self.run_worker, daemon=True, name="gprobe").start()
        self.log("[gprobe] %s | wallet %s %.4f SOL | nonce %s | routes %s | size %.3f SOL | fee %d micro x %d CU = "
                 "%.5f SOL | sell at landed+%d slots | max trades %d, max loss %.3f SOL" % (
                     "ARMED (REAL MONEY)" if self.fire else "dry (signs, never sends)", self.b.me,
                     (self.start_bal or 0) / 1e9, "ok" if self.nonce_bh else "none (dry uses a recent blockhash)",
                     ",".join("%s(tip %g)" % (r.name, r.tip_sol if r.tips else 0) for r in self.routes), self.sol,
                     self.micro, self.cu_limit, self.micro * self.cu_limit / 1e15, self.sell_after_slots,
                     self.max_trades, self.max_loss_sol))

    def _keepwarm(self):
        while True:
            self.sleep(20)
            for r in self.routes:
                r.warm()
            try:
                self.refresh_global()
                self.recent_bh = self.latest_blockhash()
            except Exception:
                pass

    # stream thread: queue only
    def on_migrate(self, ev):
        self.q.put((self.clock(), ev))

    def run_worker(self, stop=None):
        while stop is None or not stop.is_set():
            try:
                t_q, ev = self.q.get(timeout=0.2)
            except queue.Empty:
                continue
            self.handle(ev, t_q)

    def handle(self, ev, t_q=None):
        t0 = self.clock()
        seen = ev.get("seen_ts") or t0
        rec = {"kind": "gprobe", "pool": ev["pool"], "mint": ev["mint"], "v": ev.get("v"), "slot_c": ev["slot"],
               "seen_ts": seen, "ms_into_slot": ev.get("ms_into_slot"), "pos_in_slot": ev.get("pos_in_slot"),
               "ms_queue": round(1000 * (t0 - (t_q or t0)), 2), "armed": self.fire}
        try:
            self._handle(ev, rec, seen)
        except Exception as e:         # noqa: BLE001
            rec["error"] = repr(e)[:300]
            self.write(rec)

    def buy_ixs(self, st, lamports, min_out, tip):
        """creation_probe's buy with the sniper's own CU limit; without a nonce (dry) the advance ix is dropped."""
        dummy = self.b.nonce_pub is None
        if dummy:
            self.b.nonce_pub = cp.SYSTEM
        try:
            ixs = self.b.buy_ixs(st, lamports, min_out, self.micro, tip)
        finally:
            if dummy:
                self.b.nonce_pub = None
        ixs[1:3] = self.b.budget(self.micro, self.cu_limit)
        return ixs[1:] if dummy else ixs

    def _skip(self, rec, why):
        rec["skip"] = why
        self.write(rec)

    def _handle(self, ev, rec, seen):
        if (ev.get("quote_mint") or WSOL) != WSOL:
            return self._skip(rec, "quote not WSOL")
        if self.fire:
            if os.path.exists(self.halt_path):
                return self._skip(rec, "halt file")
            if self.trades >= self.max_trades:
                return self._skip(rec, "max trades reached")
            if self.nonce_bh is None:
                return self._skip(rec, "no nonce")
            if self.start_bal - (self._last_bal or 0) >= self.max_loss_sol * 1e9:
                return self._skip(rec, "max loss reached")
        prog = cp.token_program_for(ev["pool"], ev["base_vault"], ev["mint"])
        if prog is None:
            return self._skip(rec, "token program unknown")
        t_c0 = self.clock()
        creator = curve_creator(self.account(curve_address(ev["mint"]), "processed"))
        t_c1 = self.clock()
        rec["ms_creator"] = round(1000 * (t_c1 - t_c0), 1)
        if creator is None:
            return self._skip(rec, "curve creator unreadable")
        rec["creator"], rec["token_prog"] = creator, "2022" if prog == TOKEN_2022 else "spl"
        st = state_for(ev, self.glob, creator, prog, self.seed_sol_lam, self.seed_tok_raw)
        lamports = int(self.sol * 1e9)
        exp = cp.expected_tokens(st, lamports)
        min_out = max(1, exp * (10_000 - self.slip_bps) // 10_000)
        bh = self.nonce_bh or self.recent_bh
        variants = []
        for r in self.routes:
            tip = r.tip(st["addr"] + r.name)
            raw, sig = self.b.compile(self.buy_ixs(st, lamports, min_out, tip), bh)
            variants.append({"route": r.name, "raw": raw, "sig": sig, "tip_sol": (tip[1] / 1e9) if tip else 0.0})
        t_b = self.clock()
        rec.update({"size_sol": self.sol, "exp_tokens": exp, "min_out": min_out,
                    "ms_seen_to_creator": round(1000 * (t_c1 - seen), 1),
                    "ms_seen_to_signed": round(1000 * (t_b - seen), 1),
                    "ms_sign": round(1000 * (t_b - t_c1), 1),
                    "variants": [{k: v[k] for k in ("route", "sig", "tip_sol")} for v in variants]})
        if not self.fire:
            rec["would_trade"] = True
            return self._skip(rec, "not armed")
        self._trade(ev, rec, seen, st, variants, prog)

    def _trade(self, ev, rec, seen, st, variants, prog):
        bal0 = self._last_bal
        sent = []
        for v, r in zip(variants, self.routes):
            r.send(v["raw"], sent.append)
        t_sent = self.clock()
        self.trades += 1
        rec.update({"bal_before": bal0, "ms_seen_to_sent": round(1000 * (t_sent - seen), 1)})
        landed = self._await_land(variants)
        rec["send_results"] = list(sent)
        if landed is None:
            rec["landed"] = None
            rec["nonce_kill"] = cp.CreationProbe._kill_nonce(self)
        else:
            rec.update({"landed_route": landed["route"], "landed_sig": landed["sig"], "landed_slot": landed["slot"],
                        "landed_err": landed["err"], "d_slot": (landed["slot"] - ev["slot"]) if landed["slot"] else None,
                        "ms_seen_to_landed_seen": round(1000 * (landed["seen"] - seen), 1)})
        tok_acct = cp.ata(self.b.me, prog, ev["mint"])
        if landed is not None and not landed["err"]:
            rec["sell"] = self._sell(st, tok_acct, landed)
        elif self._token_balance(tok_acct):
            rec["sell"] = self._sell(st, tok_acct, None)
        rec["close"] = self._close_token(tok_acct, prog)
        self.sleep(1.0)
        rec["bal_after"] = self.balance()
        self._last_bal = rec["bal_after"]
        rec["true_net_sol"] = (rec["bal_after"] - bal0) / 1e9
        rec["true_net_pct"] = round(100 * rec["true_net_sol"] / self.sol, 2)
        try:
            self.refresh_nonce()
        except Exception as e:         # noqa: BLE001
            rec["nonce_refresh_error"] = repr(e)[:160]
        self.write(rec)
        self.log("[gprobe] %s landed %s d_slot %s hold %s net %+.4f SOL (%s%%)" % (
            ev["pool"][:8], rec.get("landed_route"), rec.get("d_slot"), (rec.get("sell") or {}).get("hold_slots"),
            rec["true_net_sol"], rec["true_net_pct"]))
        if landed is not None and not landed["err"] and landed["slot"]:
            threading.Thread(target=self._block_position, args=(ev, landed), daemon=True).start()

    def _await_land(self, variants, poll=0.05):
        sigs = [v["sig"] for v in variants]
        t_end = self.clock() + self.land_wait_s
        while self.clock() < t_end:
            try:
                for v, s in zip(variants, self._statuses(sigs)):
                    if s:
                        return {"route": v["route"], "sig": v["sig"], "slot": s.get("slot"), "err": s.get("err"),
                                "seen": self.clock()}
            except Exception:          # noqa: BLE001
                pass
            self.sleep(poll)
        return None

    def _sell_due(self, landed, t_land_seen):
        """Stream slot >= landed + GRAD_SELL_AFTER_SLOTS, or the same number of slot times after landing was seen
        (backstop if the stream stalls or landing was seen late)."""
        now_slot = self.slot_now()
        if landed and landed.get("slot") and now_slot is not None and now_slot >= landed["slot"] + self.sell_after_slots:
            return "slot"
        if self.clock() - t_land_seen >= self.sell_after_slots * SLOT_S:
            return "time"
        return None

    def _sell(self, st, tok_acct, landed):
        """Sell the whole balance; resend the newest sell every 50 ms; a fresh sell at 2x fee (cap 8x) each new slot,
        until the balance reads 0 or GRAD_SELL_MAX_S passes."""
        t_land = (landed or {}).get("seen") or self.clock()
        why = None
        if landed is not None:
            while why is None:
                why = self._sell_due(landed, t_land)
                if why is None:
                    self.sleep(0.02)
        out = {"trigger": why or "leftover", "send_slot": self.slot_now(), "tries": []}
        t0 = self.clock()
        mult, last_slot, cur = 1, None, None
        while self.clock() - t0 < self.sell_max_s:
            slot = self.slot_now()
            if cur is None or (slot is not None and slot != last_slot and self.clock() - cur["t"] >= SLOT_S * 0.75):
                qty = self._token_balance(tok_acct)
                if not qty:
                    if cur is None:
                        self.sleep(0.1)
                        qty = self._token_balance(tok_acct)
                    if not qty:
                        break
                micro = self.micro * mult
                tip = (cp._pick(cp.SENDER_TIPS, st["addr"] + str(len(out["tries"]))), 5_000) if self.sender_swqos_url \
                    else None
                raw, sig = self.b.compile(self.b.sell_ixs(st, qty, micro, tip), self.latest_blockhash())
                cur = {"raw": raw, "sig": sig, "t": self.clock()}
                out["tries"].append({"sig": sig, "qty": qty, "micro": micro, "slot": slot})
                mult, last_slot = min(mult * 2, 8), slot
            for url in [self.rpc_url] + ([self.sender_swqos_url] if self.sender_swqos_url else []):
                try:
                    self.http.post(url, {"jsonrpc": "2.0", "id": 1, "method": "sendTransaction",
                                         "params": [cur["raw"], {"encoding": "base64", "skipPreflight": True,
                                                                 "maxRetries": 0}]})
                except Exception:      # noqa: BLE001
                    pass
            self.sleep(0.05)
            try:
                ss = self._statuses([t["sig"] for t in out["tries"]])
            except Exception:          # noqa: BLE001
                ss = []
            hit = next(((t, s) for t, s in zip(out["tries"], ss) if s and not s.get("err")), None)
            if hit:
                out.update({"sell_sig": hit[0]["sig"], "sell_slot": hit[1].get("slot"),
                            "hold_slots": (hit[1].get("slot") - landed["slot"])
                            if landed and landed.get("slot") and hit[1].get("slot") else None})
                return out
        out.update({"sell_slot": None, "hold_slots": None})
        return out

    def _block_position(self, ev, landed):
        """Our place in the landed block among txs touching the pool: migration first, then who."""
        rec = {"kind": "gprobe_block", "pool": ev["pool"], "slot": landed["slot"], "slot_c": ev["slot"]}
        try:
            self.sleep(2.0)
            blk = self.rpc("getBlock", [landed["slot"], {"encoding": "json", "transactionDetails": "accounts",
                                                         "maxSupportedTransactionVersion": 0, "rewards": False,
                                                         "commitment": "confirmed"}]) or {}
            touch = []
            for i, t in enumerate(blk.get("transactions") or []):
                keys = [a.get("pubkey") if isinstance(a, dict) else a
                        for a in ((t.get("transaction") or {}).get("accountKeys") or [])]
                if ev["pool"] in keys:
                    sig = ((t.get("transaction") or {}).get("signatures") or [None])[0]
                    who = "us" if sig == landed["sig"] else ("migration" if PUMP in keys else "other")
                    touch.append([i, who, bool((t.get("meta") or {}).get("err"))])
            rec["pool_txs"] = touch
            whos = [w for _i, w, err in touch if not err]
            rec["rank_behind_migration"] = (whos.index("us") - whos.index("migration")) \
                if "us" in whos and "migration" in whos else None
        except Exception as e:         # noqa: BLE001
            rec["error"] = repr(e)[:200]
        self.write(rec)

    # -- factory -------------------------------------------------------------------------------------------------
    @classmethod
    def from_env(cls, fire=False, out="grad-probe.jsonl", log=print, slot_now=None, start=True):
        from solders.keypair import Keypair
        kpath = _env("GRAD_KEY", "/root/grad_key.json")
        kp = load_keypair(kpath) if os.path.exists(kpath) else None
        k = os.environ.get("HELIUS_MAIN_KEY")
        if fire and os.environ.get("CONFIRM") == "1":
            if not k:
                raise RuntimeError("HELIUS_MAIN_KEY missing from the env (~/.shredenv): armed mode needs it")
            if kp is None:
                raise RuntimeError("no sniper wallet at %s (run: grad_probe.py keygen, then fund it)" % kpath)
        k = k or os.environ.get("HELIUS_API_KEY")
        if not k:
            raise RuntimeError("no HELIUS_MAIN_KEY / HELIUS_API_KEY in the env")
        if kp is None:
            kp = Keypair()             # dry: ephemeral signer, never funded
        http = cp.Http()
        nonce_pub = None
        npath = _env("GRAD_NONCE_KEY", os.path.join(HERE, "grad_nonce.json"))
        if os.path.exists(npath):
            nonce_pub = str(Keypair.from_bytes(bytes(json.load(open(npath)))).pubkey())
        p = cls(kp, "https://mainnet.helius-rpc.com/?api-key=" + k, make_routes(k, http, log), out, fire=fire,
                nonce_pub=nonce_pub, log=log, http=http, slot_now=slot_now,
                sol=_env("GRAD_SOL", 0.05, float), max_trades=_env("GRAD_MAX_TRADES", 3, int),
                max_loss_sol=_env("GRAD_MAX_LOSS_SOL", 0.05, float), slip_bps=_env("GRAD_SLIP_BPS", 1500, int),
                micro=_env("GRAD_PRIORITY_MICRO", 3_000_000, int), cu_limit=_env("GRAD_CU_LIMIT", 250_000, int),
                sell_after_slots=_env("GRAD_SELL_AFTER_SLOTS", 3, int), land_wait_s=_env("GRAD_LAND_WAIT_S", 2.0, float),
                sell_max_s=_env("GRAD_SELL_MAX_S", 4.0, float), seed_sol=_env("GRAD_SEED_SOL", 67.4, float),
                seed_tok=_env("GRAD_SEED_TOK", 2.069e8, float),
                sender_swqos_url="https://beta.helius-rpc.com/fast?api-key=%s&swqos_only=true" % k)
        if start:
            p.start()
        return p


def load_keypair(path):
    from solders.keypair import Keypair
    dd = json.load(open(path))
    dd = dd[0] if isinstance(dd, list) and dd and isinstance(dd[0], list) else dd
    return Keypair.from_bytes(bytes(dd))


# -- CLI ----------------------------------------------------------------------------------------------------------
def _cli(start=False):
    return GradProbe.from_env(fire=False, out=os.devnull, log=lambda s: None, start=start)


def cmd_keygen():
    from solders.keypair import Keypair
    path = _env("GRAD_KEY", "/root/grad_key.json")
    if os.path.exists(path):
        print("sniper wallet already at %s: %s (nothing done)" % (path, load_keypair(path).pubkey()))
        return 1
    kp = Keypair()
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as fh:
        json.dump(list(bytes(kp)), fh)
    print("sniper wallet %s saved to %s (mode 600). Fund it, then: grad_probe.py nonce-create" % (kp.pubkey(), path))
    return 0


def cmd_nonce(p, which):
    os.environ.setdefault("CREATION_NONCE_KEY", _env("GRAD_NONCE_KEY", os.path.join(HERE, "grad_nonce.json")))
    os.environ["CREATION_NONCE_KEY"] = _env("GRAD_NONCE_KEY", os.path.join(HERE, "grad_nonce.json"))
    if which == "nonce-create":
        return nonce_create(p, os.environ["CREATION_NONCE_KEY"])
    return {"nonce-show": cp.cmd_nonce_show, "nonce-close": cp.cmd_nonce_close}[which](p)


def nonce_create(p, npath, wait_s=60.0, sleep=time.sleep):
    """Create the sniper's durable nonce account (12-17 fix: creation_probe's version took a PROCESSED blockhash
    and sent with default preflight, so Helius simulated at finalized -> BlockhashNotFound, after it had already
    saved the key). Here: blockhash + preflight at confirmed, key saved atomically and REUSED if a saved key has
    no account on chain yet, wait for confirmation. Idempotent: an existing nonce account = nothing sent."""
    import base64
    from solders.hash import Hash
    from solders.keypair import Keypair
    from solders.message import MessageV0
    from solders.system_program import create_nonce_account
    from solders.transaction import VersionedTransaction
    if os.path.exists(npath):
        nk = Keypair.from_bytes(bytes(json.load(open(npath))))
        info = (p.rpc("getAccountInfo", [str(nk.pubkey()), {"encoding": "base64", "commitment": "confirmed"}])
                or {}).get("value")
        if info:
            print("nonce account %s already exists on chain; nothing sent (nonce-show to read it)" % nk.pubkey())
            return 0
        print("saved nonce key %s has no account on chain yet: creating it with that key" % nk.pubkey())
    else:
        nk = Keypair()
        tmp = npath + ".tmp"
        with open(tmp, "w") as fh:
            json.dump(list(bytes(nk)), fh)
        os.chmod(tmp, 0o600)
        os.replace(tmp, npath)
    payer = p.b.kp
    rent = p.rpc("getMinimumBalanceForRentExemption", [cp.NONCE_SPACE])
    bal = (p.rpc("getBalance", [str(payer.pubkey()), {"commitment": "confirmed"}]) or {}).get("value", 0)
    if bal < rent + 10_000:
        print("ABORT: sniper wallet %s has %.6f SOL, needs %.6f (rent + fee); fund it first"
              % (payer.pubkey(), bal / 1e9, (rent + 10_000) / 1e9))
        return 1
    ixs = list(create_nonce_account(payer.pubkey(), nk.pubkey(), payer.pubkey(), rent))
    bh = p.rpc("getLatestBlockhash", [{"commitment": "confirmed"}])["value"]["blockhash"]
    tx = VersionedTransaction(MessageV0.try_compile(payer.pubkey(), ixs, [], Hash.from_string(bh)), [payer, nk])
    sig = p.rpc("sendTransaction", [base64.b64encode(bytes(tx)).decode(),
                                    {"encoding": "base64", "preflightCommitment": "confirmed"}])
    print("sent nonce create %s (rent %.5f SOL, refundable with nonce-close) https://solscan.io/tx/%s"
          % (nk.pubkey(), rent / 1e9, sig), flush=True)
    t0 = time.time()
    while time.time() - t0 < wait_s:
        v = ((p.rpc("getSignatureStatuses", [[sig]]) or {}).get("value") or [None])[0]
        if v and v.get("confirmationStatus") in ("confirmed", "finalized"):
            if v.get("err"):
                print("FAILED on chain: %s" % (v["err"],))
                return 1
            print("nonce account confirmed; key %s" % npath)
            return 0
        sleep(2)
    print("not confirmed after %.0f s; rerun nonce-create (it checks the chain first, never makes a second one)"
          % wait_s)
    return 1


def newest_pool(path):
    if not os.path.exists(path):
        return None
    pools = [json.loads(x).get("pool") for x in open(path) if '"kind": "migration"' in x]
    return pools[-1] if pools else None


def cmd_selftest(p, pool=None):
    """Simulate every route's buy on an EXISTING graduated pool (no send): checks the account layout, that the curve's
    creator equals the pool's coin_creator, the token program match, nonce and tips; prints CU used."""
    p.refresh_global(force=True)
    if p.b.nonce_pub:
        p.refresh_nonce()
    pool = pool or newest_pool(os.path.join(HERE, "grad-events.jsonl"))
    if not pool:
        print("FAIL: pass a graduated pool address (none in grad-events.jsonl yet)")
        return 1
    pl = parse_pool(p.account(pool, "confirmed"))
    if not pl or pl["quote_mint"] != WSOL:
        print("FAIL: %s is not a token/WSOL pumpswap pool" % pool)
        return 1
    creator = curve_creator(p.account(curve_address(pl["base_mint"]), "confirmed"))
    prog = cp.token_program_for(pool, pl["base_vault"], pl["base_mint"])
    print("pool %s mint %s prog %s | pool coin_creator %s | curve creator %s -> %s" % (
        pool, pl["base_mint"], prog, pl["coin_creator"], creator,
        "MATCH" if creator == pl["coin_creator"] else "MISMATCH"))
    bv = int.from_bytes((p.account(pl["base_vault"], "confirmed") or bytes(72))[64:72], "little")
    qv = int.from_bytes((p.account(pl["quote_vault"], "confirmed") or bytes(72))[64:72], "little")
    print("reserves now: %.3f SOL, %.4e tokens | wallet %s %.4f SOL | nonce %s | routes %s" % (
        qv / 1e9, bv / 1e6, p.b.me, p.balance() / 1e9, p.nonce_bh,
        [(r.name, r.tip_sol if r.tips else 0) for r in p.routes]))
    ev = {"pool": pool, "mint": pl["base_mint"], "quote_mint": WSOL, "base_vault": pl["base_vault"],
          "quote_vault": pl["quote_vault"]}
    st = state_for(ev, p.glob, creator or pl["coin_creator"], prog, qv, bv)
    lam = int(p.sol * 1e9)
    exp = cp.expected_tokens(st, lam)
    mo = max(1, exp * (10_000 - p.slip_bps) // 10_000)
    bh = p.nonce_bh or p.latest_blockhash()
    ok = creator == pl["coin_creator"] and prog is not None
    for r in p.routes:
        tip = r.tip(pool + r.name)
        raw, _sig = p.b.compile(p.buy_ixs(st, lam, mo, tip), bh)
        res = p.rpc("simulateTransaction", [raw, {"encoding": "base64", "sigVerify": False,
                                                  "replaceRecentBlockhash": not p.b.nonce_pub,
                                                  "commitment": "processed"}])
        val = (res or {}).get("value") or {}
        err = val.get("err")
        ok = ok and err is None
        tail = [ln for ln in (val.get("logs") or []) if "rror" in ln or "failed" in ln][-2:]
        print("  buy via %-6s tip %.4f  sim err %s  CU %s %s" % (r.name, (tip[1] / 1e9) if tip else 0, err,
                                                               val.get("unitsConsumed"), " | ".join(tail)))
    print("SELFTEST %s (size %.3f SOL, expected tokens %d, min out %d)%s" % (
        "OK" if ok else "FAIL", p.sol, exp, mo,
        "" if p.b.nonce_pub else " [no nonce yet: an unfunded wallet fails sim with an account/insufficient-funds "
                                 "error; the layout is fine if the logs reach the pump_amm program]"))
    return 0 if ok else 1


def summarize(path, events_path=None):
    """Decisions/trades from grad-probe.jsonl; with grad-events.jsonl, our would-be position: ms from the migration
    shred to our signed buy vs the ms the first outside swap on that pool showed up in the stream."""
    from collections import Counter
    recs = [json.loads(x) for x in open(path) if x.strip()]
    pr = [r for r in recs if r.get("kind") == "gprobe"]
    med = lambda xs: (sorted(xs)[len(xs) // 2] if xs else None)  # noqa: E731
    q = lambda xs, f: (sorted(xs)[min(len(xs) - 1, int(f * len(xs)))] if xs else None)  # noqa: E731
    out = ["migrations handled %d | skips: %s" % (len(pr), ", ".join(
        "%s %d" % kv for kv in Counter(r.get("skip") or "traded" for r in pr).most_common(6)))]
    for k in ("ms_queue", "ms_creator", "ms_sign", "ms_seen_to_signed", "ms_seen_to_sent"):
        xs = [r[k] for r in pr if r.get(k) is not None]
        if xs:
            out.append("%-18s median %s  p90 %s  max %s  (n %d)" % (k, med(xs), q(xs, 0.9), max(xs), len(xs)))
    if events_path and os.path.exists(events_path):
        evs = {}
        for x in open(events_path):
            if '"kind": "migration"' in x:
                e = json.loads(x)
                evs[e["pool"]] = e
        ahead, gaps = 0, []
        for r in pr:
            e = evs.get(r["pool"])
            if not e or r.get("ms_seen_to_signed") is None:
                continue
            first = next((f for f in e.get("follow") or [] if f[0] == 0 and f[6] != e.get("payer")), None)
            if first is None:
                continue
            gaps.append(first[7] - r["ms_seen_to_signed"])
            ahead += first[7] > r["ms_seen_to_signed"]
        if gaps:
            out.append("would-be position: signed before the first outside slot-C swap reached the stream in %d of "
                       "%d (%.0f%%); margin ms median %s p10 %s p90 %s (positive = we were ready first; still needs "
                       "send + leader time)" % (ahead, len(gaps), 100 * ahead / len(gaps), med(gaps), q(gaps, 0.1),
                                               q(gaps, 0.9)))
    tr = [r for r in pr if r.get("send_results") is not None]
    if tr:
        out.append("buys sent %d | landed %d (failed %d) by route %s | d_slot %s | hold %s" % (
            len(tr), sum(1 for r in tr if r.get("landed_route")), sum(1 for r in tr if r.get("landed_err")),
            dict(Counter(r.get("landed_route") for r in tr if r.get("landed_route"))),
            dict(Counter(r.get("d_slot") for r in tr if r.get("landed_route"))),
            dict(Counter((r.get("sell") or {}).get("hold_slots") for r in tr if r.get("sell")))))
        blk = {b["pool"]: b for b in recs if b.get("kind") == "gprobe_block"}
        out.append("rank behind migration (0 = right behind): %s" % dict(Counter(
            (blk.get(r["pool"]) or {}).get("rank_behind_migration") for r in tr if r.get("landed_route"))))
        nets = [r["true_net_sol"] for r in tr if r.get("true_net_sol") is not None]
        out.append("true net %d trades total %+.4f SOL mean %+.4f wins %d" % (
            len(nets), sum(nets), sum(nets) / len(nets) if nets else 0.0, sum(1 for x in nets if x > 0)))
        for r in tr[-10:]:
            out.append("  %s C %s %s d_slot %s rank %s hold %s net %s SOL (%s%%)" % (
                r["pool"][:8], r.get("slot_c"), r.get("landed_route"), r.get("d_slot"),
                (blk.get(r["pool"]) or {}).get("rank_behind_migration"), (r.get("sell") or {}).get("hold_slots"),
                r.get("true_net_sol"), r.get("true_net_pct")))
    print("\n".join(out))
    return out


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    cmd = argv[0] if argv else "status"
    if cmd == "summary":
        summarize(argv[1] if len(argv) > 1 else os.path.join(HERE, "grad-probe.jsonl"),
                  argv[2] if len(argv) > 2 else os.path.join(HERE, "grad-events.jsonl"))
        return 0
    if cmd == "keygen":
        return cmd_keygen()
    p = _cli()
    if cmd in ("nonce-create", "nonce-show", "nonce-close"):
        return cmd_nonce(p, cmd)
    if cmd == "selftest":
        return cmd_selftest(p, argv[1] if len(argv) > 1 else None)
    if cmd == "status":
        print("sniper wallet %s %.4f SOL | nonce %s | routes %s | CONFIRM=%s" % (
            p.b.me, p.balance() / 1e9, p.b.nonce_pub, [r.name for r in p.routes], os.environ.get("CONFIRM")))
        return 0
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main())
