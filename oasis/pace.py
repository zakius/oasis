"""The rate limits of the services oasis asks, shared by all its processes: the API and every worker ask MusicBrainz,
TorBox and Apple Music from one address, so they keep to one limit. Each service's next free turn is a row of the pace
table, taken in one transaction: a turn is `every` seconds after the one before, waited for (MusicBrainz, TorBox), or
up to `burst` turns are taken at once and none past those (Apple Music: a token bucket, GCRA). A service that pushed
back is held: no turns till then.

A process that has no database (tests, one-off commands) keeps its limits in memory."""
import sqlite3
import threading
import time
from contextlib import contextmanager

path = None  # oasis's database, once the server or a worker opened it (server.Oasis)
mine = sqlite3.connect(":memory:", check_same_thread=False, isolation_level=None)
mine.execute("create table pace(service text primary key, next real not null, held real not null)")
mine.execute("create table pace_search(service text primary key, until real not null)")
lock = threading.Lock()


@contextmanager
def store():
    """The pace table, in a transaction."""
    if path is None:
        with lock:
            yield mine
        return
    db = sqlite3.connect(path, timeout=30, isolation_level=None)
    try:
        db.execute("begin immediate")
        yield db
        db.execute("commit")
    finally:
        db.close()


def wait_turn(service: str, every: float, *, priority_until: float = 0):
    """Wait for a turn, rechecking holds when it comes. The newest interactive search gets first refusal on the
    next turn across all workers. Older prefixes still run and fill the cache. A dead worker loses its place at
    the search deadline."""
    while True:
        with store() as db:
            now = time.time()
            next, held = db.execute("select next, held from pace where service = ?", (service,)).fetchone() or (0.0, 0.0)
            ready = max(next, held)
            if priority_until > now:
                db.execute("insert into pace_search values (?, ?) on conflict(service) do update set until = max(until, excluded.until)",
                           (service, priority_until))
            if ready <= now:
                row = db.execute("select until from pace_search where service = ?", (service,)).fetchone()
                if not row or row[0] <= max(priority_until, now):
                    db.execute("insert or replace into pace values (?, ?, ?)", (service, now + every, held))
                    if row:
                        db.execute("delete from pace_search where service = ?", (service,))
                    return
                ready = min(row[0], now + every)
        time.sleep(ready - now)


def take_turn(service: str, every: float, burst: int):
    """Takes one of the service's turns, up to burst of them at once and one every seconds after; OSError at once when
    none is free."""
    now = time.time()
    with store() as db:
        next, held = db.execute("select next, held from pace where service = ?", (service,)).fetchone() or (0.0, 0.0)
        if held > now or max(next, now) + every - now > burst * every:
            raise OSError(f"skipped: {service} takes {burst} requests in {burst * every:g} s")
        db.execute("insert or replace into pace values (?, ?, ?)", (service, max(next, now) + every, held))


def hold(service: str, seconds: float):
    """The service pushed back (busy, too many requests): no turns for seconds."""
    with store() as db:
        db.execute("insert into pace values (?, 0, ?) on conflict(service) do update set held = max(held, excluded.held)",
                   (service, time.time() + seconds))


def held(service: str) -> bool:
    with store() as db:
        row = db.execute("select held from pace where service = ?", (service,)).fetchone()
    return bool(row and row[0] > time.time())


def forget():
    """This process's own limits start afresh (tests)."""
    with lock:
        mine.execute("delete from pace")
        mine.execute("delete from pace_search")
