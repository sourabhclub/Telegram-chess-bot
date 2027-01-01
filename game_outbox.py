"""Fair retry scheduler. Optional SQLite journal for local development only."""
import json
import sqlite3
import threading
import time
from collections import OrderedDict


class GameOutbox:
    def __init__(self, path=None):
        self.lock = threading.RLock()
        self.wake = threading.Event()
        self.pending = OrderedDict()
        self.failures = {}
        self.unwritten = set()
        self.heartbeat = time.monotonic()
        self.db = None
        self.quarantined = 0
        if path is None:
            return
        self.db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("CREATE TABLE IF NOT EXISTS pending (gid TEXT PRIMARY KEY, state TEXT)")
        self.db.execute("CREATE TABLE IF NOT EXISTS quarantine (gid TEXT, state TEXT)")
        for gid, state in self.db.execute("SELECT gid,state FROM pending ORDER BY rowid").fetchall():
            try:
                data = json.loads(state)
                if not isinstance(data, dict) or type(data.get('revision', 0)) is not int:
                    raise ValueError('Invalid snapshot')
                self.pending[gid] = data
            except (ValueError, TypeError, RecursionError):
                self.quarantine(gid)

    def quarantine(self, gid):
        with self.lock:
            self.quarantined += 1
            if self.db is not None:
                self.db.execute('INSERT INTO quarantine SELECT gid,state FROM pending WHERE gid=?', (gid,))
                self.db.execute('DELETE FROM pending WHERE gid=?', (gid,))
            self.pending.pop(gid, None)
            self.failures.pop(gid, None)
            self.unwritten.discard(gid)

    def put(self, gid, snapshot):
        with self.lock:
            self.pending[gid] = snapshot
            self.wake.set()
            if self.db is None:
                return
            self.unwritten.add(gid)
            self.db.execute("INSERT OR REPLACE INTO pending VALUES (?,?)",
                            (gid, json.dumps(snapshot, separators=(',', ':'))))
            self.unwritten.discard(gid)

    def acknowledge(self, gid, snapshot):
        with self.lock:
            # A later move may have arrived while the database was committing.
            if self.pending.get(gid) is snapshot:
                if self.db is not None:
                    self.db.execute("DELETE FROM pending WHERE gid=?", (gid,))
                self.pending.pop(gid, None)
                self.unwritten.discard(gid)
            elif gid in self.pending:
                self.pending.move_to_end(gid)
            self.failures.pop(gid, None)

    def step(self, persist):
        with self.lock:
            self.heartbeat = now = time.monotonic()
            self.wake.clear()
            for gid, snapshot in self.pending.items():
                if self.failures.get(gid, (0, 0))[1] <= now:
                    break
            else:
                return False
            # A replacement arriving during this write must yield to other games.
            self.pending.move_to_end(gid)
        try:
            persist(gid, snapshot)
            self.acknowledge(gid, snapshot)
        except Exception:
            with self.lock:
                count = self.failures.get(gid, (0, 0))[0] + 1
                self.failures[gid] = (count, time.monotonic() + min(30, 2 ** min(count, 5)))
                self.pending.move_to_end(gid)
            raise
        return True

    def status(self):
        with self.lock:
            return dict(quarantined=self.quarantined, pending=len(self.pending), retrying=len(self.failures),
                        journal_errors=len(self.unwritten), alive=time.monotonic()-self.heartbeat < 90)
