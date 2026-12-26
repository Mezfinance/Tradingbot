"""Live round_trip_share of a pump.fun curve for the graduation ride sniper (12-19, Jerome: 'let's just smash it').

round_trip_share = wallets that both bought and sold on the curve / unique wallets that traded it, from the curve's
creation up to our ride buy. Same definition as research/gradfilter/gradfilter.py features() (curve_trade below is a
copy of its trade parser: trader = token owner whose balance moved opposite to the curve's, sign = SOL into the
curve). The study's lead (no-big-buy class): rts <= ~0.30 rode +11..15% vs a +0..4% base.

The WS / shred watch only starts ~10 SOL from completion, so the history is paged from Helius
getTransactionsForAddress (MAIN key RPC url, status succeeded, jsonParsed, 10 credits per 100 txs):
  * init: mint (caller's mint_fn), the curve's first successful tx slot (signatures call), the current slot;
  * history: [first_slot, start_slot) cut into GRAD_RTS_CHUNKS slot ranges paged in parallel (asc), one page per
    work item, so several curves share GRAD_RTS_THREADS workers, closest-to-completion first;
  * tail: from start_slot on, re-read every GRAD_RTS_TAIL_S while the curve is watched and within GRAD_RTS_TAIL_SOL of completion (asc, slot >= last slot seen,
    signatures already seen at that slot skipped).
rts is READY once every history chunk is done; the tail keeps it current (rts_age_s = time since the last tail read).
Credits (12-19, Jerome's speed test: H7Y2 = 10,280 credits, ~85k curve txs for 5,443 trades): init counts the curve's
txs with signatures-only calls (10 credits per 1,000) and a curve whose full history would pass GRAD_RTS_MAX_CREDITS
is not loaded (state 'capped' -> the trigger sees rts unknown; the same cap stops a history mid-way as a backstop), loading stops for the
UTC day past GRAD_RTS_DAY_CREDITS (state 'budget'), and the tail reads a curve only after a WS push showed it
changed (a stalled curve near completion costs nothing). The Arm starts a curve only at <= GRAD_RTS_START_SOL left.
Every page is checkpointed to GRAD_RTS_DIR/<curve>.json (atomic), so a restart resumes where it stopped.
Read-only, never sends anything.
"""
from __future__ import annotations

import collections
import heapq
import itertools
import json
import os
import threading
import time

WSOL = "So11111111111111111111111111111111111111112"
PUMP = "6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P"
MIGRATE_V2 = bytes.fromhex("bbcb121fceedfe29")
SUPPLY = 1_000_000_000.0
B58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"

THREADS = 6
CHUNKS = 6
LIMIT = 250
TAIL_S = 3.0
RETRY_S = 2.0       # 12-19 (SCLAUDE 'history error'): an errored history is retried this long after the error ...
RETRY_MAX = 5       # ... up to this many times per process (was: never retried while the sniper ran)
TAIL_SOL = 3.0      # tail re-reads only while <= this many SOL are left (Arm passes max(this, cap + 1)): credits
MAX_RETRIES = 4
RATE_RETRIES = 6   # 12-26: tries for a rate-limited call (waits 2, 4, 8, 16, 30 s)
MAX_CREDITS = 3000   # per curve history (0 = no cap)
DAY_CREDITS = 150000  # per UTC day, history + tail (0 = no cap)
HERE = os.path.dirname(os.path.abspath(__file__))
DIR = os.path.join(HERE, "grad-rts")


def _b58decode(s: str) -> bytes:
    n = 0
    for ch in s:
        n = n * 58 + B58.index(ch)
    raw = n.to_bytes((n.bit_length() + 7) // 8, "big") if n else b""
    pad = len(s) - len(s.lstrip("1"))
    return b"\x00" * pad + raw


def keys_of(tx: dict) -> list:
    msg = ((tx.get("transaction") or {}).get("message") or {})
    return [a.get("pubkey") if isinstance(a, dict) else a for a in msg.get("accountKeys") or []]


def tok_amount(b: dict) -> float:
    u = b.get("uiTokenAmount") or {}
    try:
        return int(u.get("amount") or 0) / 10 ** int(u.get("decimals") or 0)
    except (TypeError, ValueError):
        return float(u.get("uiAmount") or 0.0)


def balances(tx: dict, side: str) -> dict:
    out = {}
    for b in (tx.get("meta") or {}).get(side) or []:
        k = (b.get("owner"), b.get("mint"))
        out[k] = out.get(k, 0.0) + tok_amount(b)
    return out


def is_migrate(tx: dict) -> bool:
    msg = ((tx.get("transaction") or {}).get("message") or {})
    ixs = list(msg.get("instructions") or [])
    for inner in (tx.get("meta") or {}).get("innerInstructions") or []:
        ixs += inner.get("instructions") or []
    for ix in ixs:
        if ix.get("programId") != PUMP or "data" not in ix:
            continue
        try:
            if _b58decode(ix["data"])[:8] == MIGRATE_V2:
                return True
        except ValueError:
            continue
    return False


def curve_trade(tx: dict, curve: str, mint: str):
    """One curve tx -> (trader, sol_in_to_curve, tokens_to_trader, curve_ata_after) or None.
    Copy of research/gradfilter/gradfilter.py curve_trade (keep the two the same)."""
    meta = tx.get("meta") or {}
    if meta.get("err") is not None:
        return None
    keys = keys_of(tx)
    sol = 0.0
    if curve in keys:
        i = keys.index(curve)
        pre, post = meta.get("preBalances") or [], meta.get("postBalances") or []
        if i < len(pre) and i < len(post):
            sol += (post[i] - pre[i]) / 1e9
    pre, post = balances(tx, "preTokenBalances"), balances(tx, "postTokenBalances")
    sol += post.get((curve, WSOL), 0.0) - pre.get((curve, WSOL), 0.0)
    if is_migrate(tx):
        return None
    c0, c1 = pre.get((curve, mint)), post.get((curve, mint))
    if c1 is None:
        return None
    d_curve = c1 - (c0 if c0 is not None else SUPPLY)
    if abs(d_curve) < 1e-6:
        return None
    best, who = 0.0, None
    for (owner, m), v in post.items():
        if m != mint or owner == curve:
            continue
        d = v - pre.get((owner, m), 0.0)
        if d * d_curve < 0 and abs(d) > abs(best):
            best, who = d, owner
    for (owner, m), v in pre.items():
        if m == mint and owner != curve and (owner, m) not in post and -v * d_curve < 0 and v > abs(best):
            best, who = -v, owner
    if who is None:
        who = (keys or [None])[0]
        best = -d_curve
    return who, round(sol, 9), round(best, 3), round(c1, 3)


def rts_of(w: dict):
    """(round_trip_share, wallets, both) from wallet -> bits (1 bought, 2 sold)."""
    n = len(w)
    both = sum(1 for b in w.values() if b == 3)
    return (both / max(n, 1)), n, both


def holders_of(pos: dict, ready: bool = True) -> dict:
    """12-20 (gradfilter rugsign: top10 >= 0.5 skip, both halves +): holders / top1 / top10 of supply from net curve
    tokens per wallet, same definition as gradfilter.features (wallets holding > 1 token, curve trades only, no
    wallet-to-wallet transfers). None until the whole history is read."""
    if not ready:
        return {"top10": None, "top1": None, "holders": None}
    v = sorted((x for x in pos.values() if x > 1.0), reverse=True)
    return {"top10": round(sum(v[:10]) / SUPPLY, 4), "top1": round(v[0] / SUPPLY, 4) if v else 0.0,
            "holders": len(v)}


class Hist:
    """History state of one curve (checkpointed as JSON)."""

    def __init__(self, curve, mint=None):
        self.curve, self.mint = curve, mint
        self.first_slot = self.start_slot = None
        self.chunks: list[dict] = []          # {lo, hi, tok, done, pages}
        self.tail_slot = None
        self.tail_seen: list = []             # signatures already counted at tail_slot
        self.w: dict[str, int] = {}
        self.pos: dict[str, float] = {}       # 12-20 wallet -> net curve tokens (top10 / holders, as gradfilter features)
        self.trades = self.pages = self.credits = 0
        self.txs = None                       # succeeded curve txs at init (counted when a credit cap is set)
        self.err = None
        self.t_err, self.retries, self.gen = None, 0, 0    # in memory only: retry clock / count, step generation
        self.t_start = self.t_ready = self.t_tail = None
        self.state = "new"                    # new -> hist -> ready | capped | budget | error

    def to_json(self):
        return {k: getattr(self, k) for k in ("curve", "mint", "first_slot", "start_slot", "chunks", "tail_slot",
                                              "tail_seen", "w", "pos", "trades", "pages", "credits", "txs", "err", "t_start",
                                              "t_ready", "t_tail", "state")}

    @classmethod
    def from_json(cls, d):
        h = cls(d["curve"], d.get("mint"))
        if "pos" not in d:      # 12-20: checkpoint from before top10 tracking -> read the history again
            return h
        for k, v in d.items():
            if hasattr(h, k):
                setattr(h, k, v)
        return h

    def add(self, tx):
        t = curve_trade(tx, self.curve, self.mint)
        if not t:
            return
        who, sol = t[0], t[1]
        if not who:
            return
        self.pos[who] = self.pos.get(who, 0.0) + (t[2] or 0.0)
        b = self.w.get(who, 0)
        if sol > 0:
            b |= 1
        elif sol < 0:
            b |= 2
        self.w[who] = b
        self.trades += 1

    @property
    def ready(self):
        return self.state == "ready"


class Tracker:
    def __init__(self, post, url, mint_fn, log=print, threads=THREADS, chunks=CHUNKS, limit=LIMIT, tail_s=TAIL_S,
                 path=DIR, active=None, clock=time.time, sleep=time.sleep, tail_sol=TAIL_SOL,
                 max_credits=MAX_CREDITS, day_credits=DAY_CREDITS):
        self.post, self.url, self.mint_fn, self.log = post, url, mint_fn, log
        self.threads, self.nchunks, self.limit, self.tail_s, self.tail_sol = threads, chunks, limit, tail_s, tail_sol
        self.path, self.active, self.clock, self.sleep = path, active or (lambda c: True), clock, sleep
        self.h: dict[str, Hist] = {}
        self.lock = threading.RLock()     # re-entrant: save() snapshots under it, also from code that holds it
        self._save_lock = threading.Lock()
        self.cv = threading.Condition(self.lock)
        self.heap: list = []
        self.seq = itertools.count()
        self.prio: dict[str, float] = {}
        self.credits = self.calls = self.errors = 0
        self.err_kinds = collections.Counter()
        self.max_credits, self.day_credits = max_credits, day_credits
        self.day, self.day_used = None, 0
        self.dirty: dict[str, bool] = {}
        self._tl = threading.local()
        os.makedirs(path, exist_ok=True)

    # -- rpc ---------------------------------------------------------------------------------------------------
    def call(self, method, params, credits_fn=lambda r: 10):
        """12-26 (Jerome on the free plan; 125 errors in 976 calls, YOGHURT 'JSONDecodeError'): errors are counted by
        kind (err_kinds: HTTP status / JSON-RPC code / conn), and a rate-limit reply (HTTP 429, code -32429, 'rate'
        / 'max usage') gets RATE_RETRIES tries with longer waits (2..30 s) before the curve is marked 'error'."""
        wait, attempt, tries = 1.0, 0, MAX_RETRIES
        while True:
            self.calls += 1
            try:
                r = self.post(self.url, {"jsonrpc": "2.0", "id": 1, "method": method, "params": params})
            except Exception as e:  # noqa: BLE001
                err = repr(e).replace(self.url, "<rpc>")[:160]
                st = getattr(e, "status", None)
                kind = "http_%s" % st if st is not None else type(e).__name__
            else:
                if not r.get("error"):
                    res = r.get("result")
                    c = credits_fn(res)
                    self.credits += c
                    self._tl.cost = c
                    day = int(self.clock() // 86400)
                    if day != self.day:
                        self.day, self.day_used = day, 0
                    self.day_used += c
                    return res
                err = str(r.get("error"))[:160]
                code = (r.get("error") or {}).get("code") if isinstance(r.get("error"), dict) else None
                kind = "rpc_%s" % code
            self.errors += 1
            self.err_kinds[kind] += 1
            rate = kind in ("http_429", "rpc_-32429") or any(w in err.lower() for w in ("429", "rate limit",
                                                                                           "max usage", "too many"))
            if rate and tries == MAX_RETRIES:
                tries, wait = RATE_RETRIES, 2.0
            attempt += 1
            if attempt >= tries:
                raise RuntimeError("%s failed: %s" % (method, err))
            self.sleep(wait)
            wait = min(wait * 2, 30 if rate else 16)

    def gtfa(self, curve, opts):
        o = {"transactionDetails": "full", "limit": self.limit, "encoding": "jsonParsed",
             "maxSupportedTransactionVersion": 1, "sortOrder": "asc"}
        o.update(opts)
        full = o["transactionDetails"] == "full"
        return self.call("getTransactionsForAddress", [curve, o],
                         lambda r: max(10, 10 * -(-len((r or {}).get("data") or []) // 100)) if full else 10)

    # -- checkpoint --------------------------------------------------------------------------------------------
    def _file(self, curve):
        return os.path.join(self.path, curve + ".json")

    def save(self, h):
        """12-19 (SCLAUDE 'history error' FileNotFoundError): worker threads saved the same curve at once through ONE
        .tmp name, so one os.replace moved the other's file away. Now: snapshot under the lock, one writer at a time,
        a temp name per thread."""
        with self.lock:
            data = json.dumps(h.to_json(), separators=(",", ":"))
        with self._save_lock:
            tmp = "%s.%d.%d.tmp" % (self._file(h.curve), os.getpid(), threading.get_ident())
            with open(tmp, "w") as f:
                f.write(data)
            os.replace(tmp, self._file(h.curve))

    # -- scheduling --------------------------------------------------------------------------------------------
    def _push(self, curve, step):
        heapq.heappush(self.heap, (self.prio.get(curve, 99.0), next(self.seq), curve, step))
        self.cv.notify()

    def over_day(self):
        return bool(self.day_credits) and self.day == int(self.clock() // 86400) and self.day_used >= self.day_credits

    def watch(self, curve, rem_sol=99.0):
        """Start (or resume from its checkpoint) the history of a curve; cheap and idempotent. A changed rem_sol
        (a WS push after a trade) marks the curve for the next tail read."""
        with self.lock:
            if self.prio.get(curve) != rem_sol:
                self.dirty[curve] = True
                self._reprio(curve, rem_sol)
            self.prio[curve] = rem_sol         # latest SOL left: history order + whether the tail runs
            if curve in self.h:
                h = self.h[curve]
                if (h.state == "error" and h.retries < RETRY_MAX and h.t_err is not None
                        and self.clock() - h.t_err >= RETRY_S):
                    h.retries += 1
                    self.log("[grts] %s retry %d after: %s" % (curve[:8], h.retries, h.err))
                    h.state = "hist" if h.chunks else "new"
                    self._queue(curve, h)
                return
            h = None
            if os.path.exists(self._file(curve)):
                try:
                    h = Hist.from_json(json.load(open(self._file(curve))))
                except (OSError, ValueError, KeyError):
                    h = None
            if h is None or h.state in ("error", "budget"):
                h = Hist(curve) if h is None or h.state == "error" else h
                if h.state == "budget":
                    h.state = "hist" if h.chunks else "new"
            self.h[curve] = h
            self._queue(curve, h)

    def _reprio(self, curve, rem_sol):
        """12-21: steps already queued keep the SOL left they were pushed with. A curve queued at ~20 SOL out sat
        behind every closer curve's chunk pages and was still 'new, chunks 0/0' when it reached the cap (21 ride
        skips 'top10 unknown (history new)'). Now a changed SOL left re-keys the curve's queued steps (same steps, no
        copies, so nothing runs twice). Lock held."""
        hit = False
        for i, e in enumerate(self.heap):
            if e[2] == curve and e[0] != rem_sol:
                self.heap[i] = (rem_sol, e[1], e[2], e[3])
                hit = True
        if hit:
            heapq.heapify(self.heap)

    def _queue(self, curve, h):
        """Queue a history's remaining steps under a new generation (steps of an older one are dropped). Lock held."""
        h.gen = getattr(h, "gen", 0) + 1
        if h.state == "new":
            self._push(curve, ("init", None, h.gen))
        else:
            for i, ch in enumerate(h.chunks):
                if not ch["done"]:
                    self._push(curve, ("chunk", i, h.gen))

    def worker(self, stop=None):
        while stop is None or not stop.is_set():
            with self.lock:
                while not self.heap:
                    self.cv.wait(0.5)
                    if stop is not None and stop.is_set():
                        return
                _, _, curve, step = heapq.heappop(self.heap)
                h = self.h.get(curve)
            if h is None:
                continue
            self.run_step(h, step)

    def run_step(self, h, step):
        try:
            self.step(h, step)
        except Exception as e:  # noqa: BLE001
            h.err, h.state, h.t_err = repr(e)[:200], "error", self.clock()
            self.log("[grts] %s %s failed: %s" % (h.curve[:8], step[0], h.err))
            try:
                self.save(h)
            except OSError:
                pass

    def step(self, h, step):
        if len(step) > 2 and step[2] != getattr(h, "gen", 0):
            return       # queued before a retry: the retry queued its own copy
        if step[0] == "init":
            return self._init(h)
        if not self.active(h.curve):
            return       # curve no longer watched (completed / dropped): stop paging
        if h.state != "hist":
            return       # capped / budget / error: stop paging
        if self.over_day():
            with self.lock:
                h.state = "budget"
            self.log("[grts] %s day credit cap %d reached: history stopped" % (h.curve[:8], self.day_credits))
            self.save(h)
            return
        if self.max_credits and h.credits >= self.max_credits:
            with self.lock:
                h.state = "capped"
            self.log("[grts] %s history capped at %d credits (%d trades, %d wallets so far)" % (
                h.curve[:8], h.credits, h.trades, len(h.w)))
            self.save(h)
            return
        ch = h.chunks[step[1]]
        opts = {"filters": {"slot": {"gte": ch["lo"], "lt": ch["hi"]}, "status": "succeeded"}}
        if ch.get("tok"):
            opts["paginationToken"] = ch["tok"]
        res = self.gtfa(h.curve, opts) or {}
        data = res.get("data") or []
        with self.lock:
            for tx in data:
                h.add(tx)
            h.pages += 1
            h.credits += getattr(self._tl, "cost", 10)
            ch["pages"] = ch.get("pages", 0) + 1
            ch["tok"] = res.get("paginationToken")
            if not data or not ch["tok"]:
                ch["done"] = True
            if all(c["done"] for c in h.chunks) and h.state == "hist":
                h.state, h.t_ready = "ready", self.clock()
            else:
                if not ch["done"]:
                    self._push(h.curve, ("chunk", step[1], h.gen))
        self.save(h)

    def _init(self, h):
        if self.over_day():
            h.state = "budget"
            self.save(h)
            return
        h.t_start = self.clock()
        if not h.mint:
            h.mint = self.mint_fn(h.curve)
            if not h.mint:
                raise RuntimeError("no mint maps to this curve")
        # signatures only (10 credits per call of up to 1,000): the first slot, and with a per-curve cap the curve's
        # tx count first, so a curve too busy for the cap costs ~1% of its full history instead of the cap
        # 12-19 (9tjdTi51 capped at 3,010 credits mid-load): the old bound was 10 full txs per credit, but a full page
        # of LIMIT (250) txs bills 10 x ceil(250 / 100) = 30 credits (0.12 per tx; H7Y2 10,280 credits / ~85k txs),
        # and the count calls + one partial last page per chunk come on top. A curve near the cap passed the count
        # and then hit the cap with no rts. Now: txs the cap really pays for, and a full estimate before loading.
        per_page = 10 * -(-self.limit // 100)
        allow = max(1, (self.max_credits * self.limit) // per_page) if self.max_credits else 0
        # 12-26 (Jerome: 85% capped since the restart vs 26% before, all at 240-270 credits = the count): the count
        # now keeps only NEW signatures with no error (a page token that repeats a page, or a status filter the
        # plan ignores, can no longer inflate it), stops when a page adds nothing new, and logs raw / dup / failed
        # so the 'too busy' line shows what was counted. The estimate uses this attempt's count calls only.
        d, n, tok, seen, raw, dup, bad, cc = [], 0, None, set(), 0, 0, 0, 0
        while True:
            o = {"transactionDetails": "signatures", "limit": 1000 if allow else 1, "filters": {"status": "succeeded"}}
            if tok:
                o["paginationToken"] = tok
            r = self.gtfa(h.curve, o) or {}
            page = r.get("data") or []
            h.credits += 10
            cc += 10
            if not d:
                d = page[:1]
            new = 0
            for x in page:
                raw += 1
                sig = x.get("signature") if isinstance(x, dict) else x
                if isinstance(x, dict) and x.get("err") is not None:
                    bad += 1
                    continue
                if sig in seen:
                    dup += 1
                    continue
                seen.add(sig)
                new += 1
            n += new
            tok = r.get("paginationToken")
            h.count_info = {"raw": raw, "dup": dup, "failed": bad, "pages": cc // 10}
            if allow and n > allow:
                with self.lock:
                    h.state = "capped"
                self.log("[grts] %s too busy: > %d txs (cap %d credits), history not loaded | count raw %d dup %d "
                         "failed %d pages %d" % (h.curve[:8], allow, self.max_credits, raw, dup, bad, cc // 10))
                self.save(h)
                return
            if not allow or not page or not tok or (raw > len(page) and new == 0):
                break
        h.txs = n if allow else None
        if allow:
            est = cc + (-(-n // self.limit) + self.nchunks) * per_page + 10
            if est > self.max_credits:
                with self.lock:
                    h.state = "capped"
                self.log("[grts] %s too busy: %d txs, est %d credits > cap %d, history not loaded | count raw %d dup %d "
                         "failed %d" % (h.curve[:8], n, est, self.max_credits, raw, dup, bad))
                self.save(h)
                return
        now = self.call("getSlot", [{"commitment": "processed"}])
        if not d or now is None:
            raise RuntimeError("no curve history")
        lo = int(d[0].get("slot"))
        h.first_slot, h.start_slot, h.tail_slot = lo, int(now), int(now)
        n = max(1, min(self.nchunks, (int(now) - lo) // 50 + 1))
        step = -(-(int(now) - lo) // n) or 1
        h.chunks = [{"lo": lo + i * step, "hi": min(lo + (i + 1) * step, int(now)), "tok": None, "done": False,
                     "pages": 0} for i in range(n)]
        h.chunks = [c for c in h.chunks if c["lo"] < c["hi"]] or [{"lo": lo, "hi": int(now), "tok": None,
                                                                   "done": lo >= int(now), "pages": 0}]
        with self.lock:
            h.state = "hist"
            if all(c["done"] for c in h.chunks):
                h.state, h.t_ready = "ready", self.clock()
            for i, c in enumerate(h.chunks):
                if not c["done"]:
                    self._push(h.curve, ("chunk", i, h.gen))
        self.save(h)

    # -- tail --------------------------------------------------------------------------------------------------
    def tail(self, h):
        """Read the curve's txs from tail_slot on (asc), skipping signatures already counted at tail_slot."""
        if h.tail_slot is None or h.state not in ("hist", "ready") or self.over_day():
            return
        tok, seen, lo = None, set(h.tail_seen), h.tail_slot     # filter fixed while paging with the token
        while True:
            opts = {"filters": {"slot": {"gte": lo}, "status": "succeeded"}}
            if tok:
                opts["paginationToken"] = tok
            res = self.gtfa(h.curve, opts) or {}
            data = res.get("data") or []
            with self.lock:
                h.pages += 1
                h.credits += getattr(self._tl, "cost", 10)
                for tx in data:
                    sig = ((tx.get("transaction") or {}).get("signatures") or [None])[0]
                    s = tx.get("slot")
                    if sig in seen:
                        continue
                    h.add(tx)
                    if s is not None and s > h.tail_slot:
                        h.tail_slot, seen = s, set()
                    seen.add(sig)
                h.tail_seen = sorted(seen)
                h.t_tail = self.clock()
            tok = res.get("paginationToken")
            if not data or not tok:
                break
        self.save(h)

    def tail_loop(self, stop=None):
        while stop is None or not stop.is_set():
            t0 = self.clock()
            for curve, h in list(self.h.items()):
                if not self.active(curve) or self.prio.get(curve, 99.0) > self.tail_sol:
                    continue
                with self.lock:
                    if not self.dirty.get(curve):
                        continue          # no WS push since the last read: nothing traded
                    self.dirty[curve] = False
                try:
                    self.tail(h)
                except Exception as e:  # noqa: BLE001
                    self.log("[grts] %s tail failed: %s" % (curve[:8], repr(e)[:160]))
            self.sleep(max(0.2, self.tail_s - (self.clock() - t0)))

    def start(self):  # pragma: no cover - threads
        for i in range(self.threads):
            threading.Thread(target=self.worker, daemon=True, name="grts-%d" % i).start()
        threading.Thread(target=self.tail_loop, daemon=True, name="grts-tail").start()

    # -- read --------------------------------------------------------------------------------------------------
    def value(self, curve):
        """Fields for a trigger / skip row: rts (None until the whole history is read), counts, freshness."""
        h = self.h.get(curve)
        if h is None:
            return {"rts": None, "rts_state": "untracked"}
        with self.lock:
            share, n, both = rts_of(h.w)
            done = sum(1 for c in h.chunks if c["done"])
            out = {"rts": round(share, 4) if h.ready else None, "rts_state": h.state,
                   "rts_partial": round(share, 4), "rts_wallets": n, "rts_both": both, "rts_trades": h.trades,
                   "rts_pages": h.pages, "rts_credits": h.credits, "rts_txs": h.txs, "rts_chunks": "%d/%d" % (done, len(h.chunks)),
                   "rts_hist_s": round((h.t_ready or self.clock()) - h.t_start, 1) if h.t_start else None,
                   "rts_age_s": round(self.clock() - h.t_tail, 2) if h.t_tail else None}
            out.update(holders_of(h.pos, h.ready))
            if h.err:
                out["rts_err"] = h.err
        return out

    def stats(self):
        st = {}
        for h in list(self.h.values()):
            st[h.state] = st.get(h.state, 0) + 1
        return st
