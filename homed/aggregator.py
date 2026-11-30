# homed/aggregator.py
from contextlib import contextmanager
import queue
import re
import threading
import time


class Aggregator:
    def __init__(self, adapters: dict):
        self.adapters = adapters
        self._cache = {d: [] for d in adapters}  # domain -> list[Control]
        self._lock = threading.Lock()
        self._epoch = time.time_ns()
        self._revision = 0
        self._read_started = dict.fromkeys(adapters, 0)
        self._read_applied = dict.fromkeys(adapters, 0)
        self._commands = {domain: threading.Lock() for domain in adapters}
        self._fixture_activity = threading.Condition()
        self._active_fixtures = set()
        self._waiting_fixtures = []
        self._subscribers = set()  # set[queue.Queue]

    # ── snapshots ────────────────────────────────────────────────
    def refresh_domain(self, domain):
        with self._lock:
            self._read_started[domain] += 1
            read = self._read_started[domain]
        controls = self.adapters[domain].snapshot()
        with self._lock:
            if read <= self._read_applied[domain]:
                return
            self._read_applied[domain] = read
            self._cache[domain] = controls
            self._revision += 1
        self._notify()

    def refresh_all(self):
        for d in self.adapters:
            try:
                self.refresh_domain(d)
            except Exception:
                pass

    def state(self) -> dict:
        with self._lock:
            return self._state_locked()

    def _state_locked(self):
        controls = [c.to_dict() for cs in self._cache.values() for c in cs]
        revision = f"{self._epoch:020d}.{self._revision:012d}"
        return {"controls": controls, "revision": revision}

    # ── commands ─────────────────────────────────────────────────
    @contextmanager
    def _command_lock(self, domain, path=None):
        # Whole-patio actions wait for outstanding fixture writes and block new
        # ones. Separate fixtures can make progress concurrently during a drag.
        gate = self._commands[domain]
        if domain != "fans":
            with gate:
                yield
            return
        individual = isinstance(path, str) and re.fullmatch(r"/api/(?:fans|heaters)/[A-Za-z0-9_-]+", path)
        resource = path if individual else None
        ticket = (object(), resource)
        def can_start():
            earlier = self._waiting_fixtures[:self._waiting_fixtures.index(ticket)]
            conflicts = self._active_fixtures.union(other for _, other in earlier)
            return not conflicts if resource is None else None not in conflicts and resource not in conflicts

        with self._fixture_activity:
            self._waiting_fixtures.append(ticket)
            self._fixture_activity.wait_for(can_start)
            self._waiting_fixtures.remove(ticket)
            self._active_fixtures.add(resource)
        try:
            yield
        finally:
            with self._fixture_activity:
                self._active_fixtures.remove(resource)
                self._fixture_activity.notify_all()

    def dispatch(self, domain, control_id, payload):
        with self._command_lock(domain):
            result = self.adapters[domain].command(control_id, payload)
        try:
            self.refresh_domain(domain)
        except Exception:
            pass

        return result

    def dispatch_raw(self, domain, path, body):
        with self._command_lock(domain, path):
            return self.adapters[domain].raw_command(path, body)

    def goodnight(self, domain):
        with self._command_lock(domain):
            self.adapters[domain].goodnight()

    # ── pub/sub for SSE ──────────────────────────────────────────
    def subscribe(self) -> queue.Queue:
        # Lifecycle: caller MUST call unsubscribe(q) (e.g. in a finally) when the
        # consumer disconnects, or dead queues accumulate.
        q = queue.Queue(maxsize=8)
        with self._lock:
            self._subscribers.add(q)
        return q

    def unsubscribe(self, q):
        with self._lock:
            self._subscribers.discard(q)

    def _notify(self):
        with self._lock:
            payload = self._state_locked()
            for q in self._subscribers:
                try:
                    q.put_nowait(payload)
                except queue.Full:
                    try:
                        q.get_nowait()
                    except queue.Empty:
                        pass
                    q.put_nowait(payload)

    # ── background updaters ──────────────────────────────────────
    def start(self):
        for d, adapter in self.adapters.items():
            adapter.start(lambda d=d: self._safe_refresh(d))

    def _safe_refresh(self, domain):
        try:
            self.refresh_domain(domain)
        except Exception:
            pass
