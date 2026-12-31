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
        self.t_watch = self.watch_sol = None  # 12-26: first watch() (time, SOL left) -> how long history took to load
        self.tailed = False                   # 12-26 in memory only: a tail read finished in THIS process
        self.read_sol = None                  # 12-26 in memory only: SOL left when the counted trades were last current
        self.state = "new"                    # new -> hist -> ready | capped | budget | error

    def to_json(self):
        return {k: getattr(self, k) for k in ("curve", "mint", "first_slot", "start_slot", "chunks", "tail_slot",
                                              "tail_seen", "w", "pos", "trades", "pages", "credits", "txs", "err", "t_start",
                                              "t_ready", "t_tail", "state", "t_watch", "watch_sol")}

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
        self.err_methods = collections.Counter()   # 12-26: errors by method + kind (which call gets the 429s)
        self.hist_rps = 0.0                        # 12-26 GRAD_RTS_RPS: own pace for getTransactionsForAddress
        self._hist_t = 0.0
        self._hist_lock = threading.Lock()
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
            if method == "getTransactionsForAddress" and self.hist_rps > 0:
                self._pace()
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
            self.err_methods["%s %s" % (method, kind)] += 1
            rate = kind in ("http_429", "rpc_-32429") or any(w in err.lower() for w in ("429", "rate limit",
                                                                                           "max usage", "too many"))
            if rate and tries == MAX_RETRIES:
                tries, wait = RATE_RETRIES, 2.0
            attempt += 1
            if attempt >= tries:
                raise RuntimeError("%s failed: %s" % (method, err))
            self.sleep(wait)
            wait = min(wait * 2, 30 if rate else 16)

    def _pace(self):
        """12-26 (106 history 429s in 76 min at ~0.8 history calls/s on average): history calls are spaced at least
        1 / hist_rps apart across all history threads, so the 6 threads can't burst several at once. Helius's free
        plan lists 2/s for DAS + Enhanced and no figure for this method; the default 2/s is a guess, the rpc minute
        line's method counts say whether it helps."""
        with self._hist_lock:
            now = self.clock()
            at = max(now, self._hist_t)
            self._hist_t = at + 1.0 / self.hist_rps
        if at > now:
            self.sleep(at - now)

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
            if h.t_watch is None or h.state != "ready":
                h.t_watch, h.watch_sol = self.clock(), rem_sol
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
            if len(step) > 2 and step[2] != h.gen:
                return   # 12-26: a retry re-queued this chunk while the page was in flight: its copy reads it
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
            h.read_sol = self.prio.get(h.curve)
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
                with self.lock:
                    h.tailed = True      # caught up to now at least once in this process
                    h.read_sol = self.prio.get(h.curve)
                break
        self.save(h)

    def tail_loop(self, stop=None):
        while stop is None or not stop.is_set():
            t0 = self.clock()
            # 12-31: closest to completion first, so a slow read on a far curve never holds up one near the cap
            for curve, h in sorted(list(self.h.items()), key=lambda kv: self.prio.get(kv[0], 99.0)):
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
            # 12-26 (coordinator: can a 'ready' rts be wrong?): the history chunks end at start_slot (when the load
            # began, ~20 SOL out) and the tail only reads within tail_sol of completion, so a curve that went from
            # outside the tail window to the gate in one push (or a ready checkpoint from an earlier run) had every
            # trade since start_slot missing. rts now counts only once a tail read in this process caught up to the
            # present; until then rts_state 'tail' = unknown, and the gate retries on the next push.
            fresh = h.ready and getattr(h, "tailed", False)
            st = "tail" if h.ready and not fresh else h.state
            rs, now_sol = getattr(h, "read_sol", None), self.prio.get(curve)
            out = {"rts": round(share, 4) if fresh else None, "rts_state": st, "rts_fresh": fresh,
                   "rts_stale": round(share, 4) if h.ready and not fresh else None,
                   "rts_unread_sol": round(rs - now_sol, 3) if rs is not None and now_sol is not None else None,
                   "rts_partial": round(share, 4), "rts_wallets": n, "rts_both": both, "rts_trades": h.trades,
                   "rts_pages": h.pages, "rts_credits": h.credits, "rts_txs": h.txs, "rts_chunks": "%d/%d" % (done, len(h.chunks)),
                   "rts_hist_s": round((h.t_ready or self.clock()) - h.t_start, 1) if h.t_start else None,
                   "rts_age_s": round(self.clock() - h.t_tail, 2) if h.t_tail else None,
                   "rts_watch_s": round(self.clock() - h.t_watch, 1) if h.t_watch else None,
                   "rts_watch_sol": round(h.watch_sol, 3) if h.watch_sol is not None and h.watch_sol < 99 else None,
                   "rts_wait_start_s": round(h.t_start - h.t_watch, 1) if h.t_start and h.t_watch else None}
            out.update(holders_of(h.pos, fresh))
            if h.err:
                out["rts_err"] = h.err
        return out

    def stats(self):
        st = {}
        for h in list(self.h.values()):
            st[h.state] = st.get(h.state, 0) + 1
        return st


# -- 12-26 holder check for capped curves -------------------------------------------------------------------------
HOLD_TOP = 20            # getTokenLargestAccounts returns the 20 biggest token accounts
HOLD_PAGES = 3           # token-account history pages (100 txs each) read per holder before 'partial'
HOLD_REFRESH_S = 60.0    # re-check a capped curve near the cap when the last check is older than this
HOLD_MAX_CHECKS = 10     # checks per curve per process
HOLD_THREADS = 2
# 12-26 balances mode (Jerome: 'fix the live version so it counts top holders properly'): top10 / top1 from real token
# balances for EVERY gated curve, no per-holder history reads.
BAL_START_SOL = 3.0       # extra SOL above the cap where balance reads start (grad_arm default since 12-26 ~06:20:
                          # the rts start, 20 SOL, so every watched curve has a read before it can jump into range)
BAL_REFRESH_S = 2.0       # re-read every 2 s within near_sol (cap + 1) once tokens were bought since the last read
BAL_FAR_S = 10.0          # re-read every 10 s further out once tokens were bought since the last read
BAL_IDLE_S = 30.0         # re-read even with nothing bought (transfers; keeps the crew's 45 s rule satisfied)
BAL_MAX_AGE_S = 15.0      # a read older than this is not trusted at the gate as is (grad_arm adds what was bought since)
BAL_MAX_CHECKS = 300


def holder_bits(txs, owner: str, mint: str, curve: str) -> int:
    """One holder's token-account txs -> bits: 1 bought on the curve, 2 sold on the curve, 4 got/sent tokens outside
    the curve (transfer). A curve trade = a successful tx that lists the curve and moves the owner's balance of the
    mint (up = bought, down = sold); this counts every buyer of a multi-buyer tx, unlike curve_trade."""
    b = 0
    for tx in txs or []:
        if (tx.get("meta") or {}).get("err") is not None:
            continue
        pre, post = balances(tx, "preTokenBalances"), balances(tx, "postTokenBalances")
        d = post.get((owner, mint), 0.0) - pre.get((owner, mint), 0.0)
        if abs(d) < 1e-6:
            continue
        if curve in keys_of(tx):
            b |= 1 if d > 0 else 2
        else:
            b |= 4
    return b


def top_holders(largest: list, owners: dict, curve: str, supply: float = SUPPLY) -> dict:
    """getTokenLargestAccounts value + token account -> owner -> per-owner bags (curve excluded), top1 / top10 of
    supply. Accounts whose owner is unknown count as their own holder."""
    bags: dict[str, float] = {}
    accts: dict[str, list] = {}
    for a in largest or []:
        try:
            amt = int(a.get("amount") or 0) / 10 ** int(a.get("decimals") or 0)
        except (TypeError, ValueError):
            amt = float(a.get("uiAmount") or 0.0)
        acct = a.get("address")
        own = owners.get(acct) or acct
        if own == curve or amt <= 1.0:
            continue
        bags[own] = bags.get(own, 0.0) + amt
        accts.setdefault(own, []).append(acct)
    v = sorted(bags.values(), reverse=True)
    return {"bags": bags, "accts": accts, "top10": round(sum(v[:10]) / supply, 4),
            "top1": round(v[0] / supply, 4) if v else 0.0, "n": len(v)}


class Holders:
    """12-26 (Jerome: 'check the top holders another way that doesn't need the whole history', then 'just do the RTS
    for the same wallets'). For a curve whose history is capped (too busy to load): the 20 largest token accounts of
    the mint (getTokenLargestAccounts, ~1 credit), their owners (getMultipleAccounts, ~1 credit), grouped by owner
    without the curve's own account -> top1 / top10 of supply; then each holder's own token-account history
    (getTransactionsForAddress, full txs, 100 per page, 10 credits a page, up to HOLD_PAGES, newest first, stops once
    the holder has both bought and sold) -> holder RTS = holders that both bought and sold on the curve / holders
    that traded it at all. Holders that only received tokens outside the curve are counted apart (n_transfer_only).
    Survivor caveat: these are wallets still holding, so the share is not the same measure as the whole-history rts.
    Runs on its own threads through the tracker's call() (same RateGate lane, credit counters and day cap).
    Also, with compare on, runs once on uncapped curves near the cap so both versions are logged side by side."""

    def __init__(self, tr: "Tracker", log=print, write=None, threads=HOLD_THREADS, pages=HOLD_PAGES,
                 refresh_s=HOLD_REFRESH_S, max_checks=HOLD_MAX_CHECKS, compare=True, near_sol=4.0,
                 start_sol=20.0, clock=None, mode="rts", far_s=BAL_FAR_S, idle_s=BAL_IDLE_S, mark_fn=None):
        self.tr, self.log, self.write = tr, log, write
        self.mode, self.far_s, self.idle_s = mode, far_s, idle_s
        # 12-26 ~06:20 mark_fn(curve) = tokens bought on the curve so far (grad_arm, from WS pushes): a read stores the
        # mark at its start, so the gate knows how much could have been bought since, and idle curves aren't re-read
        self.mark_fn = mark_fn
        self.owners: dict[str, str] = {}      # token account -> owner (fetched once per account)
        self.threads, self.pages, self.refresh_s, self.max_checks = threads, pages, refresh_s, max_checks
        self.compare, self.near_sol, self.start_sol = compare, near_sol, start_sol
        self.clock = clock or tr.clock
        self.r: dict[str, dict] = {}
        self.lock = threading.Lock()
        self.cv = threading.Condition(self.lock)
        self.heap: list = []
        self.seq = itertools.count()
        self.credits = self.checks = self.errors = 0

    def want(self, curve, rem_sol):
        """Cheap, any thread: queue a check when the curve is capped (or ready and compare is on) and due."""
        h = self.tr.h.get(curve)
        if h is None:
            return
        st = h.state
        with self.lock:
            r = self.r.get(curve)
            if r is not None and rem_sol > 0:
                r["rem"] = rem_sol          # bal mode: the ticker keeps refreshing quiet curves at this remainder
            if r is not None and r["state"] in ("queued", "loading"):
                return
            if self.mode == "bal":
                # every curve the gate can judge; capped / budget curves skip on rts anyway, so no reads for them
                if st in ("capped", "budget") or rem_sol > self.start_sol:
                    due = False
                # 12-31 (F7ZMmoVd skipped 'balances stale 1845s' at 1.48 SOL left: watched 4.6 h, it had used all
                # 300 reads on idle refreshes far out): the per-curve read cap no longer applies within near_sol
                # (cap + 1), where the gate needs a fresh read.
                elif r is None or r.get("t") is None:
                    due = r is None or r["n"] < self.max_checks or rem_sol <= self.near_sol
                elif r.get("state") == "error":
                    due = (r["n"] < self.max_checks or rem_sol <= self.near_sol) and self.clock() - r["t"] >= self.refresh_s
                else:
                    age = self.clock() - r["t"]
                    bought = self.bought_since(curve, r)
                    due = (r["n"] < self.max_checks or rem_sol <= self.near_sol) and (age >= self.idle_s or (bought is None or bought > 0) and age >= (
                        self.refresh_s if rem_sol <= self.near_sol else self.far_s))
            elif st == "capped" and rem_sol <= self.start_sol:
                due = r is None or (rem_sol <= self.near_sol and r["n"] < self.max_checks
                                    and self.clock() - (r.get("t") or 0) >= self.refresh_s)
            elif st == "ready" and self.compare and rem_sol <= self.near_sol:
                due = r is None
            else:
                due = False
            if not due:
                return
            r = self.r.setdefault(curve, {"n": 0, "t": None, "res": None})
            r["state"], r["why"] = "queued", st
            if rem_sol > 0:
                r["rem"] = rem_sol
            heapq.heappush(self.heap, (rem_sol, next(self.seq), curve))
            self.cv.notify()

    def bought_since(self, curve, r=None):
        """Tokens bought on the curve since the start of the newest read (None = unknown: no mark_fn / no read)."""
        r = r if r is not None else self.r.get(curve)
        res = (r or {}).get("res") or {}
        if self.mark_fn is None or res.get("mark") is None:
            return None
        return max(0.0, float(self.mark_fn(curve) or 0.0) - res["mark"])

    def worker(self, stop=None):  # pragma: no cover - thread loop
        while stop is None or not stop.is_set():
            with self.lock:
                while not self.heap:
                    self.cv.wait(0.5)
                    if stop is not None and stop.is_set():
                        return
                _, _, curve = heapq.heappop(self.heap)
            self.check(curve)

    def tick(self):
        """bal mode: re-queue due refreshes for curves with no new WS push (an idle curve inside the cap would otherwise
        only be re-read on the push that triggers it, too late for that gate)."""
        for curve, r in list(self.r.items()):
            rem = r.get("rem")
            if rem is not None and rem <= self.start_sol and self.tr.active(curve):
                self.want(curve, rem)

    def start(self):  # pragma: no cover - threads
        for i in range(self.threads):
            threading.Thread(target=self.worker, daemon=True, name="ghold-%d" % i).start()
        if self.mode == "bal":
            def loop():
                while True:
                    time.sleep(1.0)
                    try:
                        self.tick()
                    except Exception as e:  # noqa: BLE001
                        self.log("[gbal] tick error %r" % e)
            threading.Thread(target=loop, daemon=True, name="gbal-tick").start()

    def _call(self, method, params, credits_fn=lambda r: 1):
        c0 = self.tr.credits
        tl = getattr(self.tr, "_tl", None)
        if tl is not None:
            tl.prio = self.mode == "bal"     # 12-26 ~06:20: balance reads go ahead of history pages at the RateGate
        try:
            return self.tr.call(method, params, credits_fn)
        finally:
            if tl is not None:
                tl.prio = False
            self.credits += self.tr.credits - c0

    def check(self, curve):
        h = self.tr.h.get(curve)
        r = self.r.get(curve)
        if h is None or r is None:
            return
        with self.lock:
            r["state"] = "loading"
        t0, c0 = self.clock(), self.credits
        try:
            if self.tr.over_day():
                raise RuntimeError("day credit cap")
            mint = h.mint or self.tr.mint_fn(curve)
            if not mint:
                raise RuntimeError("no mint")
            mark = float(self.mark_fn(curve) or 0.0) if self.mark_fn is not None else None
            res = self.measure(curve, mint, (r.get("res") or {}).get("bitmap") or {})
            res["mark"] = mark
            res["ms"] = round(1000 * (self.clock() - t0))
            res["credits"] = self.credits - c0
            with self.lock:
                r.update(state="ready", res=res, t=self.clock(), n=r["n"] + 1, err=None)
            self.checks += 1
            if self.mode == "bal" and r["n"] > 1:
                return      # balance refreshes are quiet; the gated row carries the figures
            hv = self.tr.value(curve)
            row = {"kind": "garm_holders", "t": round(time.time(), 3), "curve": curve, "mint": mint,
                   "why": r.get("why"), "n_check": r["n"], **{k: v for k, v in res.items() if k != "bitmap"},
                   "hist_state": hv.get("rts_state"), "hist_rts": hv.get("rts"), "hist_top10": hv.get("top10"),
                   "hist_top1": hv.get("top1"), "hist_wallets": hv.get("rts_wallets")}
            if self.mode == "bal":
                self.log("[gbal] %s first balance read: top10 %.3f top1 %.3f (%d holders in the top %d accounts) | "
                         "history top10 %s top1 %s (%s) | %d credits %d ms" % (
                             curve[:8], res["top10"], res["top1"], res["holders"], res.get("accounts") or 0,
                             hv.get("top10"), hv.get("top1"), hv.get("rts_state"), res["credits"], res["ms"]))
                if self.write:
                    self.write(row)
                return
            self.log("[ghold] %s %s: top10 %.3f top1 %.3f rts %s (%d of %d traded, %d transfer-only, %d partial) | "
                     "hist rts %s top10 %s | %d credits %d ms" % (
                         curve[:8], r.get("why"), res["top10"], res["top1"],
                         "%.3f" % res["rts"] if res["rts"] is not None else "-", res["both"], res["traded"],
                         res["transfer_only"], res["partial"], hv.get("rts"), hv.get("top10"), res["credits"],
                         res["ms"]))
            if self.write:
                self.write(row)
        except Exception as e:  # noqa: BLE001
            self.errors += 1
            with self.lock:
                r.update(state="error", err=repr(e)[:160], t=self.clock(), n=r["n"] + 1)
            self.log("[ghold] %s check failed: %s" % (curve[:8], repr(e)[:160]))

    def measure(self, curve, mint, known=None):
        """-> top10 / top1 / rts among the top-20 holders. known = owner -> bits from an earlier check (owners that
        already both bought and sold are not read again)."""
        lg = (self._call("getTokenLargestAccounts", [mint, {"commitment": "confirmed"}]) or {}).get("value") or []
        lg = lg[:HOLD_TOP]
        accts = [a.get("address") for a in lg if a.get("address")]
        owners = {}
        # bal mode: a token account's owner is read once and kept (12-26 ~06:20: halves the calls of a re-read)
        ask = [a for a in accts if not (self.mode == "bal" and a in self.owners)]
        if ask:
            mm = (self._call("getMultipleAccounts", [ask, {"encoding": "jsonParsed", "commitment": "confirmed"}])
                  or {}).get("value") or []
            for a, v in zip(ask, mm):
                try:
                    owners[a] = v["data"]["parsed"]["info"]["owner"]
                except (TypeError, KeyError):
                    pass
        if self.mode == "bal":
            for a in accts:
                if a in owners:
                    self.owners[a] = owners[a]
                elif a in self.owners:
                    owners[a] = self.owners[a]
        if self.mode == "bal":
            # a failed read must never look like 'no big holders' (top10 0 would pass the gate)
            if not lg:
                raise RuntimeError("getTokenLargestAccounts empty / failed")
            if len(owners) < len(accts):
                raise RuntimeError("owners read %d of %d accounts" % (len(owners), len(accts)))
        th = top_holders(lg, owners, curve)
        if self.mode == "bal":
            return {"top10": th["top10"], "top1": th["top1"], "holders": th["n"], "traded": 0, "both": 0, "rts": None,
                    "transfer_only": 0, "partial": 0, "bitmap": {}, "accounts": len(lg),
                    "owners_read": len(owners)}
        bitmap, partial = dict(known or {}), 0
        for own, acs in th["accts"].items():
            b = bitmap.get(own, 0)
            if b & 3 == 3:
                continue
            for acct in acs:
                tok, pages = None, 0
                while pages < self.pages:
                    o = {"transactionDetails": "full", "limit": 100, "encoding": "jsonParsed",
                         "maxSupportedTransactionVersion": 1, "sortOrder": "desc", "filters": {"status": "succeeded"}}
                    if tok:
                        o["paginationToken"] = tok
                    res = self._call("getTransactionsForAddress", [acct, o],
                                     lambda x: max(10, 10 * -(-len((x or {}).get("data") or []) // 100))) or {}
                    pages += 1
                    b |= holder_bits(res.get("data") or [], own, mint, curve)
                    tok = res.get("paginationToken")
                    if b & 3 == 3 or not tok or not res.get("data"):
                        break
                else:
                    if b & 3 != 3:
                        partial += 1
                if b & 3 == 3:
                    break
            bitmap[own] = b
        cur = {o: bitmap.get(o, 0) for o in th["bags"]}
        traded = [b for b in cur.values() if b & 3]
        both = sum(1 for b in traded if b & 3 == 3)
        return {"top10": th["top10"], "top1": th["top1"], "holders": th["n"], "traded": len(traded), "both": both,
                "rts": round(both / len(traded), 4) if traded else None,
                "transfer_only": sum(1 for b in cur.values() if b & 3 == 0 and b & 4),
                "partial": partial, "bitmap": cur}

    def value(self, curve):
        r = self.r.get(curve)
        if r is None:
            return {"hold_state": "none"}
        res = r.get("res") or {}
        out = {"hold_state": r["state"] if r["state"] != "loading" or not res else "ready",
               "hold_checks": r["n"], "hold_err": r.get("err")}
        if res:
            out.update(hold_top10=res["top10"], hold_top1=res["top1"], hold_rts=res["rts"],
                       hold_holders=res["holders"], hold_traded=res["traded"], hold_both=res["both"],
                       hold_transfer_only=res["transfer_only"], hold_partial=res["partial"],
                       hold_credits=res.get("credits"), hold_mark=res.get("mark"),
                       hold_age_s=round(self.clock() - r["t"], 1) if r.get("t") else None)
        return out
