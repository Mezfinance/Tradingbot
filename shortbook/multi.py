"""Run the main paper book plus extra paper books in one Fly machine (12-07: the R3 book beside the live-mirrored one).

python -m shortbook.multi   (the image's CMD)
- always runs `python -m shortbook run` with the environment as is (the main book, and the live mirror if SB_LIVE=1);
- for each name in SB_EXTRA_BOOKS (e.g. "r3") runs another `python -m shortbook run` whose environment is
  config.book_env(env, name): SB_<NAME>_X overrides SB_X, own database /data/shortbook_<name>.db, health port 8081,
  SB_LIVE forced to 0 and SB_LIVE_CONFIRM removed, so an extra book can never place a real order.
The machine exits (and Fly restarts it) when the main book exits; an extra book that dies is restarted after 60 s
without touching the main book."""
from __future__ import annotations
import logging, os, subprocess, sys, time
from .config import book_env

RESTART_S = 60.0
log = logging.getLogger("shortbook.multi")


def extra_names(env) -> list[str]:
    return [x.strip().lower() for x in env.get("SB_EXTRA_BOOKS", "").split(",") if x.strip()]


def spawn(env) -> subprocess.Popen:
    return subprocess.Popen([sys.executable, "-m", "shortbook", "run"], env=env)


def main(env=None, popen=spawn, sleep=time.sleep, max_loops=None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    env = dict(os.environ if env is None else env)
    main_p = popen(env)
    extras = {n: [book_env(env, n), None, 0.0] for n in extra_names(env)}   # env, process, next start time
    loops = 0
    while True:
        if main_p.poll() is not None:
            log.error("main book exited (%s); stopping extra books", main_p.returncode)
            for _, p, _ in extras.values():
                if p and p.poll() is None:
                    p.terminate()
            return main_p.returncode or 1
        now = time.time()
        for n, e in extras.items():
            if e[1] is not None and e[1].poll() is not None:
                log.error("extra book %s exited (%s); restarting in %.0f s", n, e[1].returncode, RESTART_S)
                e[1], e[2] = None, now + RESTART_S
            if e[1] is None and now >= e[2]:
                log.info("starting extra paper book %s (db %s, port %s, live off)", n, e[0]["SB_DB_PATH"], e[0]["SB_HEALTH_PORT"])
                e[1] = popen(e[0])
        loops += 1
        if max_loops is not None and loops >= max_loops:
            return 0
        sleep(5.0)


if __name__ == "__main__":
    sys.exit(main())
