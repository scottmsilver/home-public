import pytest
import threading

from homed.aggregator import Aggregator
from homed.model import Control


class FakeAdapter:
    def __init__(self, domain, controls):
        self.domain = domain
        self._controls = controls
        self.commands = []
        self.started = False

    def snapshot(self):
        return self._controls

    def command(self, cid, payload):
        self.commands.append((cid, payload))

    def start(self, on_change):
        self.started = True


def test_state_merges_all_domains():
    a = FakeAdapter("fans", [Control("fans", "fans", "All Fans", "speed", on=True)])
    b = FakeAdapter("pool", [Control("pool", "spa", "Spa", "toggle", on=False)])
    agg = Aggregator({"fans": a, "pool": b})
    agg.refresh_all()
    state = agg.state()
    assert {c["domain"] for c in state["controls"]} == {"fans", "pool"}


def test_slow_refresh_cannot_overwrite_a_newer_completed_snapshot():
    old_started = threading.Event()
    finish_old = threading.Event()
    adapter = FakeAdapter("fans", [])

    def snapshot():
        if threading.current_thread() is old:
            old_started.set()
            assert finish_old.wait(2)
            on = True
        else:
            on = False
        return [Control("fans", "heaters", "Heaters", "slider", on=on)]

    agg = Aggregator({"fans": adapter})
    adapter.snapshot = snapshot
    old = threading.Thread(target=agg.refresh_domain, args=("fans",))
    old.start()
    try:
        assert old_started.wait(2)
        agg.refresh_domain("fans")
        off = agg.state()
    finally:
        finish_old.set()
        old.join(2)
    assert not old.is_alive()
    assert off["controls"][0]["on"] is False
    assert agg.state() == off


def test_dispatch_routes_to_correct_adapter():
    a = FakeAdapter("fans", [])
    agg = Aggregator({"fans": a})
    agg.dispatch("fans", "fans", {"on": True})
    assert a.commands == [("fans", {"on": True})]


def test_dispatch_unknown_domain_raises():
    import pytest

    agg = Aggregator({})
    with pytest.raises(KeyError):
        agg.dispatch("nope", "x", {})


def test_subscribe_receives_notification_on_change():
    a = FakeAdapter("fans", [Control("fans", "fans", "All Fans", "speed", on=True)])
    agg = Aggregator({"fans": a})
    q = agg.subscribe()
    agg.refresh_domain("fans")  # simulate an update
    payload = q.get_nowait()  # a state payload was queued
    assert payload["controls"][0]["domain"] == "fans"


def test_start_begins_all_adapters():
    a = FakeAdapter("fans", [])
    agg = Aggregator({"fans": a})
    agg.start()
    assert a.started is True


def test_full_queue_drops_without_raising():
    a = FakeAdapter("fans", [Control("fans", "fans", "All Fans", "speed", on=True)])
    agg = Aggregator({"fans": a})
    agg.subscribe()  # never drained; maxsize is 8
    # Notify well past the queue capacity; queue.Full must be swallowed.
    for _ in range(20):
        agg.refresh_domain("fans")  # returns normally, no exception


def test_unsubscribe_stops_notifications():
    import queue

    a = FakeAdapter("fans", [Control("fans", "fans", "All Fans", "speed", on=True)])
    agg = Aggregator({"fans": a})
    q = agg.subscribe()
    agg.unsubscribe(q)
    agg.refresh_domain("fans")
    assert q.empty()
    with pytest.raises(queue.Empty):
        q.get_nowait()


def test_slow_light_allows_other_fixture_writes_and_precedes_group_off():
    from concurrent.futures import ThreadPoolExecutor

    slow_started = threading.Event()
    finish = threading.Event()
    sent = []

    class Lights(FakeAdapter):
        def raw_command(self, path, body):
            if path.endswith("/slow"):
                slow_started.set()
                assert finish.wait(3)
            sent.append(path)

    agg = Aggregator({"fans": Lights("fans", [])})
    with ThreadPoolExecutor(max_workers=3) as pool:
        slow = pool.submit(agg.dispatch_raw, "fans", "/api/fans/slow", {"lightBrightness": 40})
        try:
            assert slow_started.wait(2)
            pool.submit(agg.dispatch_raw, "fans", "/api/fans/fast", {"lightBrightness": 40}).result(2)
            off = pool.submit(agg.dispatch_raw, "fans", "/api/all", {"lightOn": False})
        finally:
            finish.set()
        slow.result(2)
        off.result(2)
    assert sent == ["/api/fans/fast", "/api/fans/slow", "/api/all"]


def test_two_writes_to_slow_light_do_not_delay_another_light():
    from concurrent.futures import ThreadPoolExecutor
    import time

    slow_started = threading.Event()
    finish = threading.Event()

    class Lights(FakeAdapter):
        def raw_command(self, path, body):
            if body == "first":
                slow_started.set()
                assert finish.wait(3)

    agg = Aggregator({"fans": Lights("fans", [])})
    with ThreadPoolExecutor(3) as pool:
        first = pool.submit(agg.dispatch_raw, "fans", "/api/fans/slow", "first")
        try:
            assert slow_started.wait(1)
            second = pool.submit(agg.dispatch_raw, "fans", "/api/fans/slow", "second")
            deadline = time.monotonic() + 1
            while time.monotonic() < deadline:
                with agg._fixture_activity:
                    if agg._waiting_fixtures:
                        break
                time.sleep(.005)
            else:
                pytest.fail("second slow write did not reach admission")
            pool.submit(agg.dispatch_raw, "fans", "/api/fans/fast", "fast").result(1)
        finally:
            finish.set()
        first.result(1)
        second.result(1)
