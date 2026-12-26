"""Live creation-slot probe (12-06, Jerome: "let's just go live with trying to hit the same slot"). REAL MONEY when
armed (`fire=True` AND env CONFIRM=1); otherwise it only logs what it would do.

Hooked onto creation_watch.CreationWatch (`on_create`, `on_mint`). For every hand-made SOL pool seen in the shred
stream at its create_pool instruction (slot C):
  1. score the pool with the creation-time filter (research/creationbuy/creation_filter.py --export-model; features
     log seed SOL, log seed tokens (UI units), UTC hour sin/cos), trade only at or above the model's top-X% cut;
  2. build the buy from the shred data alone (the RPC can't see the pool yet in slot C): reserves = the deposit
     amounts, coin_creator from the instruction data, token program from the vault address (or the mint-init seen
     in the stream), fee recipients from a cached global config;
  3. send one VERSION OF THE BUY PER ROUTE, every version on the same durable nonce (first instruction advances it),
     so at most one can ever land and only that route's tip is paid:
        sender  Helius Sender (Jito + Helius staked + other paths at once), tip 0.001 SOL to a Sender tip account
        staked  Helius staked sendTransaction (Developer plan), no tip, priority fee only
        jito    Jito sendBundle direct, tip to a Jito tip account (fetched from the block engine at start)
        + any extra JSON-RPC route given in CREATION_EXTRA_ROUTES (e.g. Nozomi) with its own tip accounts;
  4. watch the signatures; when one lands at slot L, wait SELL_DELAY_S and sell the whole token balance (one signed
     sell sent to staked RPC + Sender SWQoS-only, same signature so it can't double-land), resending on a fresh
     blockhash until it lands; then close the token account for its rent;
  5. if nothing landed within LAND_WAIT_S, advance the nonce ourselves so no stray version can land later, then
     sell anything that did land.
Every decision and trade is one JSON line: score, routes, landed route, landed slot - C, block position vs the
creation and the creator's txs, hold slots, true net (wallet SOL delta incl. tip, fees, rent, impact).

Limits (env): CREATION_SOL buy size (default 0.05), CREATION_MAX_TRADES (5), CREATION_MAX_LOSS_SOL (0.2, from the
wallet balance at start), one trade at a time, halt file CREATION_HALT (default creation.halt beside the module).

Box-flat (copied into /root/ls/prev2/ with creation_watch.py and pumpswap.py); the pumpswap helpers are copied from
tradingbot/execution/pumpswap_direct.py (tests/test_creation_probe.py keeps them in sync). One-time setup and checks:
    python creation_probe.py nonce-create | nonce-show | nonce-close | selftest [POOL] | status | summary [FILE]
"""
from __future__ import annotations

import base64
import collections
import hashlib
import http.client
import json
import math
import os
import queue
import re
import sys
import threading
import time
import urllib.parse

HERE = os.path.dirname(os.path.abspath(__file__))

PROGRAM = "pAMMBay6oceH9fJKBRHGP5D4bD4sWpmSwMn52FMfXEA"
WSOL = "So11111111111111111111111111111111111111112"
GLOBAL_CONFIG = "ADyA8hdefvWN2dbGGWFotbzWxrAvLW83WG6QCVXvJKqw"
FEE_PROGRAM = "pfeeUxB6jkeY1Hxd7CsFCAjcbHA9rWtchMGdZ6VojVZ"
ATA_PROGRAM = "ATokenGPvbdGVxr1b2hvZbsiqW5xWH25efTNsLJA8knL"
SYSTEM = "11111111111111111111111111111111"
TOKEN = "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA"
TOKEN_2022 = "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb"
NO_KEY = SYSTEM
SELL = bytes([51, 230, 133, 164, 1, 127, 131, 173])
BUY_EXACT_QUOTE_IN = bytes([198, 46, 21, 82, 180, 217, 232, 112])
EVENT_AUTHORITY = "GS4CU59F31iL7aR2Q8zVS8DRrcRnXX1yjQ66TqNVQnaR"
GLOBAL_VOLUME = "C2aFPdENg4A2HQsmrd5rTw5TaYBX5Ku887cWjbFKtZpw"
FEE_CONFIG = "5PHirr8joyTMp9JMm6nW7hNDVyEYdkzDqazxPD7RaTjx"
CU_LIMIT = 300_000
NONCE_SPACE = 80

# Helius Sender tip accounts (docs 12-06) and Nozomi's (docs 12-06); Jito's are fetched live from the block engine.
SENDER_TIPS = ["4ACfpUFoaSD9bfPdeu6DBt89gB6ENTeHBXCAi87NhDEE", "D2L6yPZ2FmmmTKPgzaMKdhu6EWZcTpLy1Vhx8uvZe7NZ",
               "9bnz4RShgq1hAnLnZbP8kbgBg1kEmcJBYQq3gQbmnSta", "5VY91ws6B2hMmBFRsXkoAAdsPHBJwRfBht4DXox3xkwn",
               "2nyhqdwKcJZR2vcqCyrYsaPVdAnFoJjiksCXJ7hfEYgD", "2q5pghRs6arqVjRvT5gfgWfWcHWmw1ZuCzphgd5KfWGJ",
               "wyvPkWjVZz1M8fHQnMMCDTQDbkManefNNhweYk5WkcF", "3KCKozbAaF75qEU33jtzozcJ29yJuaLJTy2jFdzUY8bT",
               "4vieeGHPYPG2MmyPRcYjdiDmmhN3ww7hsFNap8pVN3Ey", "4TQLFNWK8AovT1gFvda5jfw2oJeRMKEmw7aH6MGBJ3or"]
NOZOMI_TIPS = ["TEMPaMeCRFAS9EKF53Jd6KpHxgL47uWLcpFArU1Fanq", "noz3jAjPiHuBPqiSPkkugaJDkJscPuRhYnSpbi8UvC4",
               "noz3str9KXfpKknefHji8L1mPgimezaiUyCHYMDv1GE", "noz6uoYCDijhu1V7cutCpwxNiSovEwLdRHPwmgCGDNo",
               "noz9EPNcT7WH6Sou3sr3GGjHQYVkN3DNirpbvDkv9YJ", "nozc5yT15LazbLTFVZzoNZCwjh3yUtW86LoUyqsBu4L",
               "nozFrhfnNGoyqwVuwPAW4aaGqempx4PU6g6D9CJMv7Z", "nozievPk7HyK1Rqy1MPJwVQ7qQg2QoJGyP71oeDwbsu",
               "noznbgwYnBLDHu8wcQVCEw6kDrXkPdKkydGJGNXGvL7", "nozNVWs5N8mgzuD3qigrCG2UoKxZttxzZ85pvAQVrbP",
               "nozpEGbwx4BcGp6pvEdAh1JoC2CQGZdU6HbNP1v2p6P", "nozrhjhkCr3zXT3BiT4WCodYCUFeQvcdUkM7MqhKqge",
               "nozrwQtWhEdrA6W8dkbt9gnUaMs52PdAv5byipnadq3", "nozUacTVWub3cL4mJmGCYjKZTnE9RbdY5AP46iQgbPJ",
               "nozWCyTPppJjRuw2fpzDhhWbW355fzosWSzrrMYB1Qk", "nozWNju6dY353eMkMqURqwQEoM3SFgEKC6psLCSfUne",
               "nozxNBgWohjR75vdspfxR5H9ceC7XXH99xpxhVGt3Bb"]
B58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"


def b58encode(b: bytes) -> str:
    n = int.from_bytes(bytes(b), "big")
    out = ""
    while n:
        n, r = divmod(n, 58)
        out = B58[r] + out
    return "1" * (len(b) - len(bytes(b).lstrip(b"\0"))) + out


def _env(name, default, cast=str):
    v = os.environ.get(name)
    return cast(v) if v not in (None, "") else default


# -- pumpswap helpers (copied from tradingbot/execution/pumpswap_direct.py; kept in sync by the test) -----------------
def pda(seeds, program):
    from solders.pubkey import Pubkey
    return str(Pubkey.find_program_address(seeds, Pubkey.from_string(program))[0])


def key(addr):
    from solders.pubkey import Pubkey
    return bytes(Pubkey.from_string(addr))


def ata(owner, token_program, mint):
    return pda([key(owner), key(token_program), key(mint)], ATA_PROGRAM)


def parse_global(raw: bytes) -> dict:
    u64 = lambda o: int.from_bytes(raw[o:o + 8], "little")  # noqa: E731
    keys = lambda o, n: [b58encode(raw[o + 32 * i:o + 32 * i + 32]) for i in range(n)]  # noqa: E731
    o = 8 + 32
    lp, protocol, disable = u64(o), u64(o + 8), raw[o + 16]
    o += 17
    protocol_recipients = keys(o, 8)
    o += 256
    creator = u64(o)
    o += 8 + 32 + 32 + 32 + 1 + 224 + 1
    buyback = keys(o, 8)
    return {"lp_bps": lp, "protocol_bps": protocol, "creator_bps": creator, "disable": disable,
            "protocol_recipients": [k for k in protocol_recipients if k != NO_KEY],
            "buyback_recipients": [k for k in buyback if k != NO_KEY]}


def amount_out(amount_in, reserve_in, reserve_out, fee_bps):
    if amount_in <= 0 or reserve_in <= 0 or reserve_out <= 0:
        return 0
    net = amount_in * (10_000 - fee_bps) // 10_000
    return reserve_out * net // (reserve_in + net)


def swap_accounts(name, pool_addr, pool, user, base_prog, quote_prog, protocol_recipient, buyback_recipient, pump_coin):
    base, quote = pool["base_mint"], pool["quote_mint"]
    creator_auth = pda([b"creator_vault", key(pool["coin_creator"])], PROGRAM)
    acc = [(pool_addr, False, True), (user, True, True), (GLOBAL_CONFIG, False, False), (base, False, False),
           (quote, False, False), (ata(user, base_prog, base), False, True), (ata(user, quote_prog, quote), False, True),
           (pool["base_vault"], False, True), (pool["quote_vault"], False, True), (protocol_recipient, False, False),
           (ata(protocol_recipient, quote_prog, quote), False, True), (base_prog, False, False),
           (quote_prog, False, False), (SYSTEM, False, False), (ATA_PROGRAM, False, False),
           (EVENT_AUTHORITY, False, False), (PROGRAM, False, False),
           (ata(creator_auth, quote_prog, quote), False, True), (creator_auth, False, False)]
    if name == "buy_exact_quote_in":
        acc += [(GLOBAL_VOLUME, False, False),
                (pda([b"user_volume_accumulator", key(user)], PROGRAM), False, True)]
    acc += [(FEE_CONFIG, False, False), (FEE_PROGRAM, False, False)]
    if pump_coin:
        acc.append((pda([b"pool-v2", key(base)], PROGRAM), False, False))
    acc += [(buyback_recipient, False, False), (ata(buyback_recipient, quote_prog, quote), False, True)]
    return acc


def swap_data(name, amount_in, min_out):
    le = lambda n: int(n).to_bytes(8, "little")  # noqa: E731
    if name == "sell":
        return SELL + le(amount_in) + le(min_out)
    return BUY_EXACT_QUOTE_IN + le(amount_in) + le(min_out) + bytes([0])


def plan(side, token_is_base):
    if side == "buy":
        return "buy_exact_quote_in" if token_is_base else "sell"
    return "sell" if token_is_base else "buy_exact_quote_in"


def _pick(items, seed):
    return items[int(hashlib.sha1(seed.encode()).hexdigest(), 16) % len(items)]


# -- pure pieces --------------------------------------------------------------------------------------------------
def parse_nonce(raw: bytes) -> dict | None:
    """System nonce account: version u32, state u32 (1 = initialized), authority, durable blockhash, fee u64."""
    if not raw or len(raw) < 72 or int.from_bytes(raw[4:8], "little") != 1:
        return None
    return {"authority": b58encode(raw[8:40]), "blockhash": b58encode(raw[40:72])}


def token_program_for(pool_addr, vault, mint, hint=None):
    """The token side's program, from the stream's mint-init (hint) or by matching the pool's vault address."""
    if hint in (TOKEN, TOKEN_2022):
        return hint
    for prog in (TOKEN, TOKEN_2022):
        if ata(pool_addr, prog, mint) == vault:
            return prog
    return None


def features(ev, decimals, ts=None):
    """F_CREATE in creation_filter.py order: log seed SOL, log seed tokens (UI), UTC hour sin/cos."""
    token_is_base = ev["base_mint"] != WSOL
    tok_raw = ev["base_in"] if token_is_base else ev["quote_in"]
    sol = (ev["sol_in"] or 0) / 1e9
    tok = tok_raw / (10 ** decimals)
    hr = ((ts if ts is not None else ev.get("seen_ts", time.time())) % 86400) / 3600.0
    return {"log_seed_sol": math.log1p(max(sol, 0.0)), "log_seed_tok": math.log1p(max(tok, 0.0)),
            "hour_sin": math.sin(2 * math.pi * hr / 24), "hour_cos": math.cos(2 * math.pi * hr / 24)}


def score(model, feats):
    z = [(feats[n] - m) / (s or 1.0) for n, m, s in zip(model["features"], model["mu"], model["sd"])]
    return model["beta"][0] + sum(b * x for b, x in zip(model["beta"][1:], z))


def state_from_event(ev, glob, token_prog):
    """Swap state in pumpswap_direct._state's shape, from the create_pool shred alone."""
    token_is_base = ev["base_mint"] != WSOL
    pool = {k: ev[k] for k in ("base_mint", "quote_mint", "base_vault", "quote_vault", "coin_creator", "token_mint")}
    pool["coin_creator"] = pool.get("coin_creator") or NO_KEY
    return {"addr": ev["pool"], "pool": pool, "global": glob, "token_is_base": token_is_base,
            "base_prog": token_prog if token_is_base else TOKEN, "quote_prog": TOKEN if token_is_base else token_prog,
            "token_prog": token_prog, "reserves": (ev["base_in"], ev["quote_in"]), "pump_coin": False,
            "fee_bps": glob["lp_bps"] + glob["protocol_bps"] + glob["creator_bps"]}


def expected_tokens(st, lamports):
    b, q = st["reserves"]
    if st["token_is_base"]:
        return amount_out(lamports, q, b, st["fee_bps"])
    return amount_out(lamports, b, q, st["fee_bps"])


# -- transaction building -----------------------------------------------------------------------------------------
class Builder:
    def __init__(self, kp, nonce_pub=None):
        self.kp = kp
        self.me = str(kp.pubkey())
        self.nonce_pub = nonce_pub

    def _P(self, a):
        from solders.pubkey import Pubkey
        return Pubkey.from_string(a)

    def create_ata_ix(self, owner_ata, mint, prog):
        from solders.instruction import AccountMeta, Instruction
        P = self._P
        return Instruction(P(ATA_PROGRAM), bytes([1]), [
            AccountMeta(P(self.me), True, True), AccountMeta(P(owner_ata), False, True),
            AccountMeta(P(self.me), False, False), AccountMeta(P(mint), False, False),
            AccountMeta(P(SYSTEM), False, False), AccountMeta(P(prog), False, False)])

    def close_ix(self, acct, prog=TOKEN):
        from solders.instruction import AccountMeta, Instruction
        P = self._P
        return Instruction(P(prog), bytes([9]), [AccountMeta(P(acct), False, True), AccountMeta(P(self.me), False, True),
                                                  AccountMeta(P(self.me), True, False)])

    def swap_ix(self, st, side, amount_in, min_out):
        from solders.instruction import AccountMeta, Instruction
        P, g = self._P, st["global"]
        name = plan(side, st["token_is_base"])
        accs = swap_accounts(name, st["addr"], st["pool"], self.me, st["base_prog"], st["quote_prog"],
                             _pick(g["protocol_recipients"], st["addr"]), _pick(g["buyback_recipients"], self.me),
                             st["pump_coin"])
        return Instruction(P(PROGRAM), swap_data(name, amount_in, min_out), [AccountMeta(P(a), s, w) for a, s, w in accs])

    def tip_ix(self, to, lamports):
        from solders.system_program import TransferParams, transfer
        return transfer(TransferParams(from_pubkey=self._P(self.me), to_pubkey=self._P(to), lamports=int(lamports)))

    def advance_ix(self):
        from solders.system_program import AdvanceNonceAccountParams, advance_nonce_account
        return advance_nonce_account(AdvanceNonceAccountParams(nonce_pubkey=self._P(self.nonce_pub),
                                                               authorized_pubkey=self._P(self.me)))

    def budget(self, micro, cu=CU_LIMIT):
        from solders.compute_budget import set_compute_unit_limit, set_compute_unit_price
        return [set_compute_unit_limit(cu), set_compute_unit_price(int(micro))]

    def buy_ixs(self, st, lamports, min_out, micro, tip=None):
        from solders.instruction import AccountMeta, Instruction
        P = self._P
        wsol = ata(self.me, TOKEN, WSOL)
        token = st["pool"]["token_mint"]
        ixs = [self.advance_ix()] + self.budget(micro)
        if tip:
            ixs.append(self.tip_ix(tip[0], tip[1]))
        ixs += [self.create_ata_ix(wsol, WSOL, TOKEN), self.create_ata_ix(ata(self.me, st["token_prog"], token), token, st["token_prog"]),
                self.tip_ix(wsol, lamports), Instruction(P(TOKEN), bytes([17]), [AccountMeta(P(wsol), False, True)]),
                self.swap_ix(st, "buy", lamports, min_out), self.close_ix(wsol)]
        return ixs

    def sell_ixs(self, st, qty, micro, tip=None):
        wsol = ata(self.me, TOKEN, WSOL)
        ixs = self.budget(micro)
        if tip:
            ixs.append(self.tip_ix(tip[0], tip[1]))
        ixs += [self.create_ata_ix(wsol, WSOL, TOKEN), self.swap_ix(st, "sell", qty, 1), self.close_ix(wsol)]
        return ixs

    def compile(self, ixs, blockhash):
        from solders.hash import Hash
        from solders.message import MessageV0
        from solders.transaction import VersionedTransaction
        msg = MessageV0.try_compile(self.kp.pubkey(), ixs, [], Hash.from_string(blockhash))
        tx = VersionedTransaction(msg, [self.kp])
        return base64.b64encode(bytes(tx)).decode(), str(tx.signatures[0])


# -- HTTP (persistent connection per host and thread) ---------------------------------------------------------------
class Http:
    """Kept-alive JSON POST. 12-26 (grad sniper on the Helius free plan): every response's HTTP status is counted in
    Http.stats (class-wide, all instances) and a non-JSON body raises ValueError naming the status and the start of
    the body (api keys scrubbed), where it used to raise a bare JSONDecodeError that hid a 429 / 5xx. strict=True
    (history loads): any non-2xx or empty body raises at once, no immediate retry, so the caller's backoff runs."""

    stats = collections.Counter()
    _slock = threading.Lock()

    def __init__(self, timeout=4.0, strict=False):
        self.timeout, self.tl, self.strict = timeout, threading.local(), strict

    @classmethod
    def count(cls, key):
        with cls._slock:
            cls.stats[key] += 1

    def post(self, url, payload, headers=None):
        u = urllib.parse.urlsplit(url)
        path = (u.path or "/") + ("?" + u.query if u.query else "")
        body = json.dumps(payload).encode()
        hdr = {"Content-Type": "application/json", **(headers or {})}
        conns = getattr(self.tl, "c", None) or {}
        self.tl.c = conns
        for attempt in (0, 1):
            c = conns.get(u.netloc)
            reused = c is not None
            if c is None:
                cls = http.client.HTTPSConnection if u.scheme == "https" else http.client.HTTPConnection
                c = conns[u.netloc] = cls(u.netloc, timeout=self.timeout)
            try:
                c.request("POST", path, body, hdr)
                r = c.getresponse()
                data = r.read()
            except (http.client.HTTPException, OSError) as e:
                conns.pop(u.netloc, None)
                try:
                    c.close()
                except Exception:
                    pass
                # 12-26 (grad_rts: 148 RemoteDisconnected in 76 min): a kept-alive socket the server closed while it
                # sat idle fails on its next request. strict mode raised that at once (counted error + backoff
                # sleep); now a failure on a REUSED connection gets one immediate retry on a fresh one (counted
                # conn_stale). A fresh connection that fails is still a real error (conn_err) and raises in strict.
                if reused and not attempt:
                    self.count("conn_stale")
                    continue
                self.count("conn_err")
                if attempt or self.strict:
                    raise e
                continue
            st = r.status
            self.count(st)
            if self.strict and (st < 200 or st >= 300 or not data):
                raise HttpStatusError(st, data)
            if not data:
                return {}
            try:
                return json.loads(data)
            except ValueError:
                err = HttpStatusError(st, data)
                if attempt or self.strict:
                    raise err
                conns.pop(u.netloc, None)
                try:
                    c.close()
                except Exception:
                    pass
        return {}


_KEY_RE = re.compile(r"(api-key=|api_key=|apikey=)[A-Za-z0-9-]+", re.I)


class HttpStatusError(ValueError):
    """Non-JSON / non-2xx reply: status + the first 120 bytes of the body (keys scrubbed). A ValueError, so callers
    that caught the old JSONDecodeError still do."""

    def __init__(self, status, data):
        self.status = status
        txt = (data or b"")[:120].decode("utf-8", "replace").replace("\n", " ")
        super().__init__("HTTP %s: %s" % (status, _KEY_RE.sub(r"\1<key>", txt) or "<empty body>"))


class Route:
    """One send path: its own worker thread (warm connection) and its own tip rule."""

    def __init__(self, name, url, mode, tips, tip_sol, http, headers=None):
        self.name, self.url, self.mode, self.tips, self.tip_sol = name, url, mode, tips, tip_sol
        self.http, self.headers = http, headers or {}
        self.q = queue.Queue()
        threading.Thread(target=self._run, daemon=True, name="route-" + name).start()

    def tip(self, seed):
        return (_pick(self.tips, seed), int(round(self.tip_sol * 1e9))) if self.tips and self.tip_sol > 0 else None

    def send(self, raw_b64, done):
        self.q.put((raw_b64, done))

    def payload(self, raw_b64):
        if self.mode == "bundle":
            return {"jsonrpc": "2.0", "id": 1, "method": "sendBundle", "params": [[raw_b64], {"encoding": "base64"}]}
        return {"jsonrpc": "2.0", "id": 1, "method": "sendTransaction",
                "params": [raw_b64, {"encoding": "base64", "skipPreflight": True, "maxRetries": 0}]}

    def _run(self):
        while True:
            raw, done = self.q.get()
            t0 = time.time()
            try:
                r = self.http.post(self.url, self.payload(raw), self.headers)
                res = {"route": self.name, "ms": round(1000 * (time.time() - t0), 1),
                       "error": (r.get("error") or {}).get("message") if isinstance(r.get("error"), dict) else r.get("error")}
            except Exception as e:
                res = {"route": self.name, "ms": round(1000 * (time.time() - t0), 1), "error": repr(e)[:160]}
            if done:
                done(res)

    def warm(self):
        try:
            self.http.post(self.url, {"jsonrpc": "2.0", "id": 1, "method": "getHealth"}, self.headers)
        except Exception:
            pass


# -- the probe ----------------------------------------------------------------------------------------------------
class CreationProbe:
    def __init__(self, kp, rpc_url, routes, model, out, fire=False, nonce_pub=None, log=print, http=None,
                 sol=0.05, max_trades=5, max_loss_sol=0.2, slip_bps=2000, micro=100_000, sell_delay_s=0.35,
                 land_wait_s=3.0, sell_tries=6, halt_path=None, cut_pct="10.0", min_seed_sol=20.0,
                 sender_swqos_url=None, clock=time.time, sleep=time.sleep):
        self.b = Builder(kp, nonce_pub)
        self.rpc_url, self.routes, self.model, self.out = rpc_url, routes, model, out
        self.fire = bool(fire) and os.environ.get("CONFIRM") == "1"
        self.log, self.http = log, http or Http()
        self.sol, self.max_trades, self.max_loss_sol = sol, max_trades, max_loss_sol
        self.slip_bps, self.micro, self.sell_delay_s = slip_bps, micro, sell_delay_s
        self.land_wait_s, self.sell_tries, self.min_seed_sol = land_wait_s, sell_tries, min_seed_sol
        self.cut = model["cuts"][cut_pct] if model else None
        self.cut_pct = cut_pct
        self.halt_path = halt_path or os.path.join(HERE, "creation.halt")
        self.sender_swqos_url = sender_swqos_url
        self.clock, self.sleep = clock, sleep
        self.mints = {}                      # mint -> (decimals, token program) from mint-inits seen in the stream
        self.busy = threading.Lock()
        self.wlock = threading.Lock()
        self.trades = 0
        self.start_bal = None
        self.glob = None
        self.glob_ts = 0.0
        self.nonce_bh = None

    # rpc
    def rpc(self, method, params, timeout_ok=True):
        r = self.http.post(self.rpc_url, {"jsonrpc": "2.0", "id": 1, "method": method, "params": params})
        if r.get("error"):
            raise RuntimeError("%s: %s" % (method, r["error"]))
        return r.get("result")

    def account(self, addr, commitment="processed"):
        v = (self.rpc("getAccountInfo", [addr, {"encoding": "base64", "commitment": commitment}]) or {}).get("value")
        return base64.b64decode(v["data"][0]) if v else None

    def balance(self):
        return (self.rpc("getBalance", [self.b.me, {"commitment": "processed"}]) or {}).get("value", 0)

    def latest_blockhash(self):
        return self.rpc("getLatestBlockhash", [{"commitment": "processed"}])["value"]["blockhash"]

    def refresh_global(self, force=False):
        if force or self.glob is None or self.clock() - self.glob_ts > 600:
            self.glob = parse_global(self.account(GLOBAL_CONFIG, "confirmed"))
            self.glob_ts = self.clock()
        return self.glob

    def refresh_nonce(self):
        n = parse_nonce(self.account(self.b.nonce_pub, "processed")) if self.b.nonce_pub else None
        if n and n["authority"] != self.b.me:
            raise RuntimeError("nonce authority %s is not the wallet %s" % (n["authority"], self.b.me))
        self.nonce_bh = n["blockhash"] if n else None
        return self.nonce_bh

    def write(self, rec):
        with self.wlock, open(self.out, "a") as fh:
            fh.write(json.dumps(rec) + "\n")

    def start(self):
        """Read the global config, nonce and balance; warm routes. Call once before the stream starts."""
        self.refresh_global(force=True)
        self.refresh_nonce()
        self.start_bal = self.balance()
        self._last_bal = self.start_bal
        for r in self.routes:
            r.warm()
        threading.Thread(target=self._keepwarm, daemon=True).start()
        self.log("[cprobe] %s | wallet %s %.4f SOL | nonce %s | routes %s | size %.3f SOL | top %s%% cut %s | "
                 "max trades %d, max loss %.3f SOL" % (
                     "ARMED (REAL MONEY)" if self.fire else "decisions only (not armed)", self.b.me,
                     self.start_bal / 1e9, "ok" if self.nonce_bh else "MISSING", ",".join(
                         "%s(tip %g)" % (r.name, r.tip_sol if r.tips else 0) for r in self.routes),
                     self.sol, self.cut_pct, self.cut, self.max_trades, self.max_loss_sol))

    def _keepwarm(self):
        while True:
            self.sleep(30)
            for r in self.routes:
                r.warm()
            try:
                self.refresh_global()
            except Exception:
                pass

    # stream hooks
    def on_mint(self, mint, decimals, program):
        self.mints[mint] = (int(decimals), program)
        if len(self.mints) > 20000:
            for k in list(self.mints)[:5000]:
                self.mints.pop(k, None)

    def on_create(self, ev):
        t_seen = self.clock()
        rec = {"kind": "probe", "pool": ev["pool"], "mint": ev["token_mint"], "slot_c": ev["slot"],
               "seen_ts": ev.get("seen_ts"), "ms_into_slot": ev.get("ms_into_slot")}
        try:
            self._decide(ev, rec, t_seen)
        except Exception as e:
            rec["skip"] = "error %r" % (e,)
            self.write(rec)

    def _mint_info(self, ev):
        info = self.mints.get(ev["token_mint"])
        if info:
            return info[0], info[1], "stream"
        raw = self.account(ev["token_mint"], "processed")
        if not raw or len(raw) < 45:
            return None, None, "mint unreadable"
        return raw[44], None, "rpc"

    def _skip(self, rec, why):
        rec["skip"] = why
        self.write(rec)

    def _decide(self, ev, rec, t_seen):
        sol_in = (ev.get("sol_in") or 0) / 1e9
        rec["seed_sol"] = round(sol_in, 3)
        if sol_in < self.min_seed_sol:
            return self._skip(rec, "seed SOL < %g" % self.min_seed_sol)
        dec, prog_hint, src = self._mint_info(ev)
        rec["decimals"], rec["decimals_src"] = dec, src
        if dec is None:
            return self._skip(rec, src)
        f = features(ev, dec, ts=ev.get("seen_ts"))
        s = score(self.model, f)
        rec["score"], rec["cut"] = round(s, 4), self.cut
        rec["pass"] = s >= self.cut
        if not rec["pass"]:
            return self._skip(rec, "below top %s%% cut" % self.cut_pct)
        prog = token_program_for(ev["pool"], ev["base_vault"] if ev["base_mint"] != WSOL else ev["quote_vault"],
                                 ev["token_mint"], prog_hint)
        if prog is None:
            return self._skip(rec, "token program unknown")
        if not self.fire:
            rec["would_trade"] = True
            return self._skip(rec, "not armed")
        if os.path.exists(self.halt_path):
            return self._skip(rec, "halt file")
        if self.trades >= self.max_trades:
            return self._skip(rec, "max trades reached")
        if not self.busy.acquire(blocking=False):
            return self._skip(rec, "busy (one trade at a time)")
        threading.Thread(target=self._trade_guarded, args=(ev, rec, t_seen, prog), daemon=True).start()

    def _trade_guarded(self, ev, rec, t_seen, prog):
        try:
            self._trade(ev, rec, t_seen, prog)
        except Exception as e:
            rec["error"] = repr(e)[:300]
            self.write(rec)
        finally:
            self.busy.release()

    def build_variants(self, st, lamports):
        exp = expected_tokens(st, lamports)
        min_out = max(1, exp * (10_000 - self.slip_bps) // 10_000)
        out = []
        for r in self.routes:
            tip = r.tip(st["addr"] + r.name)
            raw, sig = self.b.compile(self.b.buy_ixs(st, lamports, min_out, self.micro, tip), self.nonce_bh)
            out.append({"route": r.name, "raw": raw, "sig": sig, "tip_sol": (tip[1] / 1e9) if tip else 0.0})
        return out, exp, min_out

    def _trade(self, ev, rec, t_seen, prog):
        if self.nonce_bh is None:
            return self._skip(rec, "no nonce")
        bal0 = self.last_bal()             # read after the previous trade settled (no RPC on the critical path)
        if bal0 is None:
            return self._skip(rec, "start() not run")
        if self.start_bal - bal0 >= self.max_loss_sol * 1e9:
            return self._skip(rec, "max loss reached")
        st = state_from_event(ev, self.glob, prog)
        lamports = int(self.sol * 1e9)
        variants, exp, min_out = self.build_variants(st, lamports)
        t_built = self.clock()
        sent = []
        for v, r in zip(variants, self.routes):
            r.send(v["raw"], sent.append)
        t_sent = self.clock()
        self.trades += 1
        rec.update({"bal_before": bal0, "size_sol": self.sol,
                    "exp_tokens": exp, "min_out": min_out, "ms_seen_to_built": round(1000 * (t_built - t_seen), 1),
                    "ms_seen_to_sent": round(1000 * (t_sent - t_seen), 1),
                    "variants": [{k: v[k] for k in ("route", "sig", "tip_sol")} for v in variants]})
        landed = self._await_land(variants)
        rec["send_results"] = list(sent)
        if landed is None:
            rec["landed"] = None
            rec["nonce_kill"] = self._kill_nonce()
        else:
            rec.update({"landed_route": landed["route"], "landed_sig": landed["sig"], "landed_slot": landed["slot"],
                        "landed_err": landed["err"], "d_slot": landed["slot"] - ev["slot"],
                        "ms_seen_to_landed_seen": round(1000 * (landed["seen"] - t_seen), 1)})
        tok_acct = ata(self.b.me, prog, ev["token_mint"])
        if landed is not None and not landed["err"]:
            rec["sell"] = self._sell(st, tok_acct, landed["slot"])
        else:
            qty = self._token_balance(tok_acct)
            if qty:
                rec["sell"] = self._sell(st, tok_acct, None)
        rec["close"] = self._close_token(tok_acct, prog)
        self.sleep(1.0)
        rec["bal_after"] = self.balance()
        self._last_bal = rec["bal_after"]
        rec["true_net_sol"] = (rec["bal_after"] - rec["bal_before"]) / 1e9
        rec["true_net_pct"] = round(100 * rec["true_net_sol"] / self.sol, 2)
        try:
            self.refresh_nonce()
        except Exception as e:
            rec["nonce_refresh_error"] = repr(e)[:160]
        self.write(rec)
        self.log("[cprobe] %s %s landed %s d_slot %s hold %s net %+.4f SOL (%s%%)" % (
            ev["pool"][:8], "TRADE", rec.get("landed_route"), rec.get("d_slot"),
            (rec.get("sell") or {}).get("hold_slots"), rec["true_net_sol"], rec["true_net_pct"]))
        if landed is not None and not landed["err"]:
            threading.Thread(target=self._block_position, args=(rec["pool"], landed, ev), daemon=True).start()

    def last_bal(self):
        return getattr(self, "_last_bal", self.start_bal)

    def _statuses(self, sigs):
        r = self.rpc("getSignatureStatuses", [sigs, {"searchTransactionHistory": False}]) or {}
        return r.get("value") or [None] * len(sigs)

    def _await_land(self, variants, poll=0.08):
        sigs = [v["sig"] for v in variants]
        t_end = self.clock() + self.land_wait_s
        while self.clock() < t_end:
            try:
                for v, s in zip(variants, self._statuses(sigs)):
                    if s:
                        return {"route": v["route"], "sig": v["sig"], "slot": s.get("slot"), "err": s.get("err"),
                                "seen": self.clock()}
            except Exception:
                pass
            self.sleep(poll)
        return None

    def _kill_nonce(self):
        """Advance the nonce in a plain tx so no unsent/held buy version can land later."""
        try:
            raw, sig = self.b.compile([self.b.advance_ix()] + self.b.budget(self.micro, 20_000), self.latest_blockhash())
            self.rpc("sendTransaction", [raw, {"encoding": "base64", "skipPreflight": True}])
            for _ in range(30):
                self.sleep(0.3)
                s = self._statuses([sig])[0]
                if s:
                    return {"sig": sig, "slot": s.get("slot"), "err": s.get("err")}
            return {"sig": sig, "slot": None}
        except Exception as e:
            return {"error": repr(e)[:160]}

    def _token_balance(self, acct):
        try:
            v = (self.rpc("getTokenAccountBalance", [acct, {"commitment": "processed"}]) or {}).get("value") or {}
            return int(v.get("amount") or 0)
        except Exception:
            return 0

    def _sell(self, st, tok_acct, land_slot):
        """Sell the whole balance; one signed tx per try, sent to staked RPC and Sender SWQoS-only."""
        if land_slot is not None:
            self.sleep(self.sell_delay_s)
        tries = []
        for i in range(self.sell_tries):
            qty = self._token_balance(tok_acct)
            if not qty:
                if i == 0:
                    self.sleep(0.15)
                    qty = self._token_balance(tok_acct)
                if not qty:
                    break
            tip = (_pick(SENDER_TIPS, st["addr"] + str(i)), 5_000) if self.sender_swqos_url else None
            raw, sig = self.b.compile(self.b.sell_ixs(st, qty, self.micro, tip), self.latest_blockhash())
            t0 = self.clock()
            for url in [self.rpc_url] + ([self.sender_swqos_url] if self.sender_swqos_url else []):
                try:
                    self.http.post(url, {"jsonrpc": "2.0", "id": 1, "method": "sendTransaction",
                                         "params": [raw, {"encoding": "base64", "skipPreflight": True, "maxRetries": 0}]})
                except Exception:
                    pass
            got = None
            while self.clock() - t0 < 1.6:
                self.sleep(0.08)
                try:
                    s = self._statuses([sig])[0]
                except Exception:
                    s = None
                if s:
                    got = s
                    break
            tries.append({"sig": sig, "qty": qty, "slot": got.get("slot") if got else None,
                          "err": got.get("err") if got else None})
            if got and not got.get("err"):
                return {"tries": tries, "sell_slot": got.get("slot"),
                        "hold_slots": (got.get("slot") - land_slot) if land_slot and got.get("slot") else None}
        return {"tries": tries, "sell_slot": None, "hold_slots": None}

    def _close_token(self, tok_acct, prog):
        if self._token_balance(tok_acct):
            return {"skipped": "balance left"}
        try:
            raw, sig = self.b.compile(self.b.budget(self.micro, 30_000) + [self.b.close_ix(tok_acct, prog)],
                                      self.latest_blockhash())
            self.rpc("sendTransaction", [raw, {"encoding": "base64", "skipPreflight": True}])
            return {"sig": sig}
        except Exception as e:
            return {"error": repr(e)[:160]}

    def _block_position(self, pool, landed, ev):
        """Where our buy sat in its block vs the other txs touching the pool (creation first, then the rest)."""
        rec = {"kind": "probe_block", "pool": pool, "slot": landed["slot"], "slot_c": ev["slot"]}
        try:
            self.sleep(2.0)
            blk = self.rpc("getBlock", [landed["slot"], {"encoding": "json", "transactionDetails": "accounts",
                                                         "maxSupportedTransactionVersion": 1, "rewards": False,
                                                         "commitment": "confirmed"}]) or {}
            txs = blk.get("transactions") or []
            rec["block_txs"] = len(txs)
            touch = []
            for i, t in enumerate(txs):
                keys = [a.get("pubkey") if isinstance(a, dict) else a
                        for a in ((t.get("transaction") or {}).get("accountKeys") or [])]
                if pool in keys:
                    sig = ((t.get("transaction") or {}).get("signatures") or [None])[0]
                    payer = keys[0] if keys else None
                    who = "us" if sig == landed["sig"] else ("creator" if payer == ev.get("payer") else "other")
                    touch.append([i, who, bool((t.get("meta") or {}).get("err"))])
            rec["pool_txs"] = touch
        except Exception as e:
            rec["error"] = repr(e)[:200]
        self.write(rec)

    # -- factory -------------------------------------------------------------------------------------------------
    @classmethod
    def from_env(cls, model_path, fire=False, out="creation-probe.jsonl", log=print, start=True):
        from solders.keypair import Keypair
        kp = load_keypair()
        k = os.environ.get("HELIUS_MAIN_KEY")
        if not k:
            raise RuntimeError("HELIUS_MAIN_KEY missing from the env (~/.shredenv)")
        rpc_url = "https://mainnet.helius-rpc.com/?api-key=" + k
        model = json.load(open(model_path))
        http = Http()
        routes = make_routes(k, http, log)
        nonce_pub = None
        npath = _env("CREATION_NONCE_KEY", os.path.join(HERE, "creation_nonce.json"))
        if os.path.exists(npath):
            nonce_pub = str(Keypair.from_bytes(bytes(json.load(open(npath)))).pubkey())
        p = cls(kp, rpc_url, routes, model, out, fire=fire, nonce_pub=nonce_pub, log=log, http=http,
                sol=_env("CREATION_SOL", 0.05, float), max_trades=_env("CREATION_MAX_TRADES", 5, int),
                max_loss_sol=_env("CREATION_MAX_LOSS_SOL", 0.2, float), slip_bps=_env("CREATION_SLIP_BPS", 2000, int),
                micro=_env("CREATION_PRIORITY_MICRO", 100_000, int), sell_delay_s=_env("CREATION_SELL_DELAY_S", 0.35, float),
                land_wait_s=_env("CREATION_LAND_WAIT_S", 3.0, float), cut_pct=_env("CREATION_TOP_PCT", "10.0"),
                min_seed_sol=_env("CREATION_MIN_SEED_SOL", 20.0, float),
                sender_swqos_url="https://beta.helius-rpc.com/fast?api-key=%s&swqos_only=true" % k)
        if start:
            p.start()
        return p


def load_keypair():
    from solders.keypair import Keypair
    path = _env("KEY", "/root/sandwich_key.json")
    dd = json.load(open(path))
    dd = dd[0] if isinstance(dd, list) and dd and isinstance(dd[0], list) else dd
    return Keypair.from_bytes(bytes(dd))


def jito_tip_accounts(http, base):
    for path, method in (("/api/v1/getTipAccounts", "getTipAccounts"), ("/api/v1/bundles", "getTipAccounts")):
        try:
            r = http.post(base.rstrip("/") + path, {"jsonrpc": "2.0", "id": 1, "method": method, "params": []})
            res = r.get("result")
            if isinstance(res, list) and res:
                return res
        except Exception:
            pass
    return []


def make_routes(helius_key, http, log=print):
    names = [n.strip() for n in _env("CREATION_ROUTES", "sender,staked,jito").split(",") if n.strip()]
    tip_sol = _env("CREATION_TIP_SOL", 0.001, float)
    routes = []
    for n in names:
        if n == "sender":
            routes.append(Route("sender", "https://beta.helius-rpc.com/fast?api-key=" + helius_key, "rpc",
                                SENDER_TIPS, max(tip_sol, 0.001), http))
        elif n == "staked":
            routes.append(Route("staked", "https://mainnet.helius-rpc.com/?api-key=" + helius_key, "rpc", [], 0.0, http))
        elif n == "jito":
            base = _env("JITO_BE", "https://frankfurt.mainnet.block-engine.jito.wtf")
            if not base.startswith("http"):
                base = "https://" + base
            tips = jito_tip_accounts(http, base)
            if not tips:
                log("[cprobe] jito route OFF: no tip accounts from %s" % base)
                continue
            routes.append(Route("jito", base.rstrip("/") + "/api/v1/bundles", "bundle", tips, tip_sol, http))
    for x in json.loads(_env("CREATION_EXTRA_ROUTES", "[]")):
        tips = x.get("tip_accounts") or (NOZOMI_TIPS if x.get("name") == "nozomi" else [])
        routes.append(Route(x["name"], x["url"], x.get("mode", "rpc"), tips, float(x.get("tip_sol", 0.001)), http,
                            x.get("headers")))
    return routes


# -- CLI: nonce setup, selftest, status ---------------------------------------------------------------------------
def _cli_probe(start=False):
    model = _env("CREATION_MODEL", os.path.join(HERE, "creation_model.json"))
    return CreationProbe.from_env(model, fire=False, out=os.devnull, start=start)


def cmd_nonce_create(p):
    from solders.keypair import Keypair
    from solders.pubkey import Pubkey
    from solders.system_program import create_nonce_account
    npath = _env("CREATION_NONCE_KEY", os.path.join(HERE, "creation_nonce.json"))
    if os.path.exists(npath):
        print("nonce key already at %s (nonce-show to read it); nothing done" % npath)
        return 1
    nk = Keypair()
    rent = p.rpc("getMinimumBalanceForRentExemption", [NONCE_SPACE])
    ixs = list(create_nonce_account(p.b.kp.pubkey(), nk.pubkey(), p.b.kp.pubkey(), rent))
    from solders.hash import Hash
    from solders.message import MessageV0
    from solders.transaction import VersionedTransaction
    msg = MessageV0.try_compile(p.b.kp.pubkey(), ixs, [], Hash.from_string(p.latest_blockhash()))
    tx = VersionedTransaction(msg, [p.b.kp, nk])
    with open(npath, "w") as fh:
        json.dump(list(bytes(nk)), fh)
    os.chmod(npath, 0o600)
    sig = p.rpc("sendTransaction", [base64.b64encode(bytes(tx)).decode(), {"encoding": "base64"}])
    print("nonce account %s (rent %.5f SOL, refundable with nonce-close), tx %s; key saved %s"
          % (nk.pubkey(), rent / 1e9, sig, npath))
    _ = Pubkey
    return 0


def cmd_nonce_show(p):
    if not p.b.nonce_pub:
        print("no nonce key; run nonce-create")
        return 1
    print("nonce %s blockhash %s" % (p.b.nonce_pub, p.refresh_nonce()))
    return 0


def cmd_nonce_close(p):
    from solders.system_program import WithdrawNonceAccountParams, withdraw_nonce_account
    lam = (p.rpc("getBalance", [p.b.nonce_pub]) or {}).get("value", 0)
    ix = withdraw_nonce_account(WithdrawNonceAccountParams(nonce_pubkey=p.b._P(p.b.nonce_pub),
                                                           authorized_pubkey=p.b.kp.pubkey(),
                                                           to_pubkey=p.b.kp.pubkey(), lamports=lam))
    raw, sig = p.b.compile([ix], p.latest_blockhash())
    print("withdraw %.5f SOL from nonce, tx %s" % (lam / 1e9, p.rpc("sendTransaction", [raw, {"encoding": "base64"}])))
    return 0


def event_from_chain(p, pool_addr):
    """A create-event-shaped dict for an existing pool (selftest): accounts from the pool, reserves from the vaults."""
    sys.path.insert(0, HERE)
    import pumpswap as ps  # box-flat
    pl = ps.parse_pool(p.account(pool_addr, "confirmed"))
    if not pl:
        raise RuntimeError("not a SOL-pair pumpswap pool")
    bv = ps.token_amount(p.account(pl["base_vault"], "confirmed"))
    qv = ps.token_amount(p.account(pl["quote_vault"], "confirmed"))
    return {"pool": pool_addr, "base_mint": pl["base_mint"], "quote_mint": pl["quote_mint"],
            "base_vault": pl["base_vault"], "quote_vault": pl["quote_vault"], "token_mint": pl["token_mint"],
            "coin_creator": pl["coin_creator"], "base_in": bv, "quote_in": qv,
            "sol_in": qv if pl["quote_mint"] == WSOL else bv, "slot": 0, "seen_ts": time.time()}


def cmd_selftest(p, pool=None):
    """Build every route's buy for an existing hand-made pool and simulate each (no send). Checks layout, nonce,
    tips and the sell. Default pool: the newest 'create' in creation-events.jsonl."""
    p.refresh_global(force=True)
    p.refresh_nonce()
    ev = None
    if pool is None:                       # newest pool from the measure run that still holds >= 20 SOL
        path = os.path.join(HERE, "creation-events.jsonl")
        pools = [json.loads(x)["pool"] for x in open(path).read().splitlines() if '"kind": "create"' in x]
        for cand in list(reversed(pools))[:40]:
            try:
                e = event_from_chain(p, cand)
            except Exception:
                continue
            if e["sol_in"] and e["sol_in"] >= 20 * 10**9:
                pool, ev = cand, e
                break
        if ev is None:
            print("FAIL: no recent pool with >= 20 SOL in creation-events.jsonl; pass a pool address")
            return 1
    else:
        ev = event_from_chain(p, pool)
    dec, hint, src = p._mint_info(ev)
    prog = token_program_for(pool, ev["base_vault"] if ev["base_mint"] != WSOL else ev["quote_vault"], ev["token_mint"])
    f = features(ev, dec)
    print("pool %s token %s prog %s decimals %s (%s) seed-now SOL %.2f | score %+.3f vs top %s%% cut %+.3f" % (
        pool, ev["token_mint"], prog, dec, src, ev["sol_in"] / 1e9, score(p.model, f), p.cut_pct, p.cut))
    print("wallet %s balance %.4f SOL | nonce %s | routes %s" % (p.b.me, p.balance() / 1e9, p.nonce_bh,
                                                               [(r.name, r.tip_sol if r.tips else 0) for r in p.routes]))
    if not p.nonce_bh:
        print("FAIL: no nonce (nonce-create first)")
        return 1
    st = state_from_event(ev, p.glob, prog)
    variants, exp, mo = p.build_variants(st, int(p.sol * 1e9))
    ok = True
    for v in variants:
        r = p.rpc("simulateTransaction", [v["raw"], {"encoding": "base64", "sigVerify": True,
                                                     "replaceRecentBlockhash": False, "commitment": "processed"}])
        val = (r or {}).get("value") or {}
        err = val.get("err")
        ok = ok and err is None
        tail = [ln for ln in (val.get("logs") or []) if "rror" in ln or "failed" in ln][-2:]
        print("  buy via %-7s tip %.4f  sim err %s  CU %s %s" % (v["route"], v["tip_sol"], err, val.get("unitsConsumed"),
                                                               " | ".join(tail)))
    raw, _sig = p.b.compile(p.b.sell_ixs(st, max(1, exp // 2), p.micro, (SENDER_TIPS[0], 5000)), p.latest_blockhash())
    r = p.rpc("simulateTransaction", [raw, {"encoding": "base64", "sigVerify": False, "replaceRecentBlockhash": True}])
    print("  sell sim (expected to fail: we hold no tokens) err %s" % (((r or {}).get("value") or {}).get("err"),))
    print("SELFTEST %s (expected tokens %d, min out %d)" % ("OK" if ok else "FAIL", exp, mo))
    return 0 if ok else 1


def summarize(path):
    """Decisions and trades from creation-probe.jsonl (no RPC, no keys)."""
    from collections import Counter
    recs = [json.loads(x) for x in open(path) if x.strip()]
    pr = [r for r in recs if r.get("kind") == "probe"]
    tr = [r for r in pr if r.get("variants")]
    out = ["decisions %d | passed filter %d | skips: %s" % (
        len(pr), sum(1 for r in pr if r.get("pass")),
        ", ".join("%s %d" % kv for kv in Counter(r.get("skip") for r in pr if r.get("skip")).most_common(6)))]
    out.append("buys sent %d | landed %d (failed on chain %d) | landed by route: %s" % (
        len(tr), sum(1 for r in tr if r.get("landed_route")), sum(1 for r in tr if r.get("landed_err")),
        dict(Counter(r.get("landed_route") for r in tr if r.get("landed_route")))))
    out.append("landed slot - creation slot: %s | hold slots: %s" % (
        dict(sorted(Counter(r.get("d_slot") for r in tr if r.get("landed_route")).items())),
        dict(sorted(Counter((r.get("sell") or {}).get("hold_slots") for r in tr if r.get("sell")).items(),
                    key=lambda kv: (kv[0] is None, kv[0] or 0)))))
    sent = [x["ms"] for r in tr for x in (r.get("send_results") or [])]
    s2s = sorted(r["ms_seen_to_sent"] for r in tr if r.get("ms_seen_to_sent") is not None)
    if s2s:
        out.append("ms from create shred to sent: median %s | send call ms median %s" % (
            s2s[len(s2s) // 2], sorted(sent)[len(sent) // 2] if sent else None))
    nets = [r["true_net_sol"] for r in tr if r.get("true_net_sol") is not None]
    out.append("true net: %d trades, total %+.4f SOL, mean %+.4f, wins %d" % (
        len(nets), sum(nets), (sum(nets) / len(nets)) if nets else 0.0, sum(1 for x in nets if x > 0)))
    for r in tr[-10:]:
        out.append("  %s C %s route %s d_slot %s hold %s net %s SOL (%s%%) pos %s" % (
            r["pool"][:8], r.get("slot_c"), r.get("landed_route"), r.get("d_slot"),
            (r.get("sell") or {}).get("hold_slots"), r.get("true_net_sol"), r.get("true_net_pct"),
            next(([b.get("pool_txs")] for b in recs if b.get("kind") == "probe_block" and b.get("pool") == r["pool"]),
                 [None])[0]))
    print("\n".join(out))
    return out


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    cmd = argv[0] if argv else "status"
    if cmd == "summary":
        summarize(argv[1] if len(argv) > 1 else os.path.join(HERE, "creation-probe.jsonl"))
        return 0
    p = _cli_probe()
    if cmd == "nonce-create":
        return cmd_nonce_create(p)
    if cmd == "nonce-show":
        return cmd_nonce_show(p)
    if cmd == "nonce-close":
        return cmd_nonce_close(p)
    if cmd == "selftest":
        return cmd_selftest(p, argv[1] if len(argv) > 1 else None)
    if cmd == "status":
        print("wallet %s %.4f SOL | nonce %s | routes %s" % (p.b.me, p.balance() / 1e9, p.b.nonce_pub,
                                                           [r.name for r in p.routes]))
        return 0
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main())
