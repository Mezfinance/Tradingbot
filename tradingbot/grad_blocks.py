#!/usr/bin/env python3
"""grad_blocks.py (12-23, Jerome: "wire it in so that I can block a potential trade on the dashboard").

Per-coin block list for the graduation sniper (grad_arm.py). Stdlib only, flat on the box beside grad_arm.py.

  grad-blocks.json         the block list (what is WANTED): {key: {"t", "by", "alt", "sym"}}; key = a curve or a
                           mint address, alt = the other one when known. Edited only through apply() (flock), by
                           the box command below or by gradclose.py for the dashboard's Block / Unblock button.
  grad-blocks.active.json  heartbeat written every ~1 s by the RUNNING grad_arm.py: the list it has loaded in
                           memory. The dashboard shows a coin as blocked only when this file (shipped by
                           gradclose.py) lists it, so a block is never shown before the sniper has it.

grad_arm.py reads the list in a background thread (Watcher, file stat every 0.5 s, reload on change) and checks
it from memory (one dict lookup) before every buy: ride (WS and shred triggers, again right before the send) and
the bundle tester. A blocked coin is skipped with 'blocked by Jerome (...)'. Selling an open bag never reads it.
A corrupt file keeps the previous list (never unblocks by accident); a deleted file = no blocks.

Box command (same effect as the dashboard button; MINT or CURVE address both work):
    cd /root/ls/prev2 && python3 grad_blocks.py block ADDRESS [--sym SYM]
    cd /root/ls/prev2 && python3 grad_blocks.py unblock ADDRESS
    cd /root/ls/prev2 && python3 grad_blocks.py list        # the file + what the running sniper has loaded
"""
from __future__ import annotations

import fcntl
import json
import os
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
BLOCK_FILE = "grad-blocks.json"
ACTIVE_FILE = "grad-blocks.active.json"
POLL_S = 0.5
BEAT_S = 1.0
B58 = set("123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz")


def valid(a) -> bool:
    return isinstance(a, str) and 32 <= len(a) <= 44 and set(a) <= B58


def load(path: str) -> dict:
    """The list as a dict; {} if the file is missing. Raises ValueError if it is not a JSON object."""
    try:
        with open(path) as fh:
            raw = fh.read()
    except FileNotFoundError:
        return {}
    d = json.loads(raw) if raw.strip() else {}
    if not isinstance(d, dict):
        raise ValueError("block file is not a JSON object")
    return {k: (v if isinstance(v, dict) else {}) for k, v in d.items() if valid(k)}


def _save(path: str, entries: dict) -> None:
    tmp = path + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(entries, fh, indent=1, sort_keys=True)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def apply(path: str, action: str, key: str, alt: str | None = None, sym: str | None = None, by: str = "box command",
          now: float | None = None) -> tuple[bool, dict]:
    """block / unblock one coin (key = curve or mint, alt = the other). Returns (changed, entries after)."""
    if action not in ("block", "unblock"):
        raise ValueError("action must be block or unblock")
    if not valid(key):
        raise ValueError("bad address")
    alt = alt if valid(alt) and alt != key else None
    now = time.time() if now is None else now
    with open(path + ".lock", "w") as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        entries = load(path)
        names = {key} | ({alt} if alt else set())
        hits = [k for k, v in entries.items() if k in names or v.get("alt") in names]
        if action == "block":
            if hits:
                return False, entries
            entries[key] = {"t": round(now, 1), "by": by, "alt": alt, "sym": (sym or None) and str(sym)[:16]}
        else:
            if not hits:
                return False, entries
            for k in hits:
                entries.pop(k, None)
        _save(path, entries)
        return True, entries


def keymap(entries: dict) -> dict:
    """every address (key and alt) -> the entry, with its main key under 'key'."""
    out = {}
    for k, v in entries.items():
        e = dict(v, key=k)
        out[k] = e
        if v.get("alt"):
            out[v["alt"]] = e
    return out


class Watcher:
    """In-memory copy of the block list for grad_arm.py; hit() is a dict lookup (no file I/O on the fire path)."""

    def __init__(self, d: str = HERE, log=print, clock=time.time):
        self.path = os.path.join(d, BLOCK_FILE)
        self.active_path = os.path.join(d, ACTIVE_FILE)
        self.log, self.clock = log, clock
        self.entries: dict = {}
        self.by_key: dict = {}
        self.sig = None
        self.loaded_t = None
        self.err = None
        self._beat_t = 0.0

    def poll(self) -> bool:
        """Reload if the file changed. True when the list changed."""
        try:
            st = os.stat(self.path)
            sig = (st.st_mtime_ns, st.st_size)
        except FileNotFoundError:
            sig = None
        except OSError as e:
            self.err = "stat: %r" % (e,)
            return False
        if sig == self.sig and self.loaded_t is not None:
            return False
        try:
            entries = load(self.path) if sig else {}
        except (OSError, ValueError) as e:
            self.err = "unreadable, kept the previous list: %r" % (e,)
            self.sig = sig
            self.log("[garm] block list %s" % self.err)
            return False
        changed = entries != self.entries or self.loaded_t is None
        self.entries, self.by_key = entries, keymap(entries)      # one assignment each: readers see old or new
        self.sig, self.loaded_t, self.err = sig, self.clock(), None
        if changed:
            self.log("[garm] block list: %d coin(s)%s" % (len(entries), (": " + ", ".join(
                "%s %s" % ((v.get("sym") or "?"), k[:8]) for k, v in entries.items())) if entries else ""))
        return changed

    def hit(self, *keys):
        m = self.by_key
        for k in keys:
            if k and k in m:
                return m[k]
        return None

    def heartbeat(self, force: bool = False) -> None:
        now = self.clock()
        if not force and now - self._beat_t < BEAT_S:
            return
        self._beat_t = now
        try:
            tmp = self.active_path + ".tmp"
            with open(tmp, "w") as fh:
                json.dump({"t": round(now, 2), "pid": os.getpid(), "loaded_t": self.loaded_t, "err": self.err,
                           "entries": self.entries}, fh)
            os.replace(tmp, self.active_path)
        except OSError as e:
            self.err = "heartbeat: %r" % (e,)

    def run(self, stop=None) -> None:  # pragma: no cover - loop
        while not (stop and stop.is_set()):
            try:
                if self.poll():
                    self.heartbeat(force=True)
                self.heartbeat()
            except Exception as e:  # noqa: BLE001 - never kill the sniper over the block list
                self.err = repr(e)[:200]
            time.sleep(POLL_S)

    def start(self, stop=None):  # pragma: no cover - thread
        self.poll()
        self.heartbeat(force=True)
        th = threading.Thread(target=self.run, args=(stop,), daemon=True, name="garm-blocks")
        th.start()
        return th


def read_active(d: str = HERE) -> dict | None:
    try:
        with open(os.path.join(d, ACTIVE_FILE)) as fh:
            v = json.load(fh)
        return v if isinstance(v, dict) else None
    except (OSError, ValueError):
        return None


def main(argv=None) -> int:
    a = list(sys.argv[1:] if argv is None else argv)
    if not a or a[0] not in ("block", "unblock", "list"):
        print(__doc__)
        return 2
    opt = lambda k: a[a.index(k) + 1] if k in a and a.index(k) + 1 < len(a) else None  # noqa: E731
    d = opt("--dir") or HERE
    path = os.path.join(d, BLOCK_FILE)
    if a[0] in ("block", "unblock"):
        if len(a) < 2 or not valid(a[1]):
            print("give a mint or curve address")
            return 2
        changed, entries = apply(path, a[0], a[1], alt=opt("--alt"), sym=opt("--sym"), by="box command")
        print("%s %s: %s (%d on the list)" % (a[0], a[1], "done" if changed else "no change, already so", len(entries)))
        # wait for the running sniper to pick it up (heartbeat lists it / drops it)
        t_end = time.time() + 4
        while time.time() < t_end:
            act = read_active(d) or {}
            have = a[1] in keymap(act.get("entries") or {})
            if time.time() - float(act.get("t") or 0) < 3 and have == (a[0] == "block"):
                print("sniper confirmed: it has %s loaded" % ("the block" if have else "the unblock"))
                return 0
            time.sleep(0.25)
        print("WARNING: the running sniper has not confirmed it in 4 s (grad_arm.py not running, or an old copy "
              "without the block list): check with `python3 grad_blocks.py list`")
        return 1
    try:
        entries = load(path)
    except (OSError, ValueError) as e:
        print("block file unreadable: %r" % (e,))
        entries = {}
    print("block file %s: %d coin(s)" % (path, len(entries)))
    for k, v in entries.items():
        print("  %-10s %-44s alt %s  by %s  at %s UTC" % (v.get("sym") or "?", k, (v.get("alt") or "-")[:8],
                                                       v.get("by"), time.strftime("%H:%M:%S", time.gmtime(v.get("t") or 0))))
    act = read_active(d)
    if not act:
        print("running sniper: no heartbeat file (grad_arm.py with the block list never ran here)")
    else:
        age = time.time() - float(act.get("t") or 0)
        print("running sniper: heartbeat %.1f s ago (pid %s)%s, has %d coin(s) loaded%s" % (
            age, act.get("pid"), "" if age < 3 else " STALE: not running?", len(act.get("entries") or {}),
            (", error: %s" % act["err"]) if act.get("err") else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
