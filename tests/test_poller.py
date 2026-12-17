"""Unit tests for ``mi_exporter.poller`` (SPEC §5/§7, X01/X03/X05, A02).

Covers the background poller + in-memory cache:

- A successful poll populates the cache (X01).
- A device failure sets ``up=0`` and does NOT silently retry within a tick
  (X03) — exactly one ``device.read()`` per ``poll_once``.
- The cache is concurrency-safe: a writer poller and a reader snapshot share
  it without tearing (X05); ``Snapshot`` is frozen/immutable.
- Constructing the poller performs no outbound I/O (A02).

The miIO device is a fake (T03) — no network, no real device.
"""

from __future__ import annotations

import threading
import time

import pytest

from mi_exporter.device import DeviceError, DeviceReading
from mi_exporter.poller import Cache, Poller, Snapshot


class FakeDevice:
    """Records every read; can be configured to succeed or fail."""

    def __init__(self):
        self.read_calls = 0
        self._reading = DeviceReading(temperature_celsius=20.0)
        self._error: Exception | None = None

    def succeed(self, reading: DeviceReading | None = None) -> FakeDevice:
        self._error = None
        if reading is not None:
            self._reading = reading
        return self

    def fail(self, error: Exception | None = None) -> FakeDevice:
        self._error = error if error is not None else DeviceError("offline")
        return self

    def read(self) -> DeviceReading:
        self.read_calls += 1
        if self._error is not None:
            raise self._error
        return self._reading


# --------------------------------------------------------------------------
# Successful poll populates the cache (X01)
# --------------------------------------------------------------------------
class TestSuccessfulPoll:
    def test_poll_once_populates_cache(self):
        device = FakeDevice().succeed(DeviceReading(temperature_celsius=23.5, humidity_percent=40))
        poller = Poller(device=device, interval_s=1.0)
        snap = poller.poll_once()
        assert snap.up is True
        assert snap.reading is not None
        assert snap.reading.temperature_celsius == 23.5
        assert snap.reading.humidity_percent == 40.0
        # cache reflects the same snapshot
        assert poller.snapshot().up is True
        assert poller.snapshot().reading.temperature_celsius == 23.5

    def test_poll_once_returns_snapshot(self):
        device = FakeDevice().succeed()
        poller = Poller(device=device, interval_s=1.0)
        snap = poller.poll_once()
        assert isinstance(snap, Snapshot)


# --------------------------------------------------------------------------
# Device failure -> up=0, no silent retry within a tick (X03)
# --------------------------------------------------------------------------
class TestFailure:
    def test_failure_sets_up_zero(self):
        device = FakeDevice().fail()
        poller = Poller(device=device, interval_s=1.0)
        snap = poller.poll_once()
        assert snap.up is False
        assert snap.reading is None
        assert poller.snapshot().up is False

    def test_no_silent_retry_within_a_tick(self):
        device = FakeDevice().fail()
        poller = Poller(device=device, interval_s=1.0)
        poller.poll_once()
        # Exactly one attempt per tick — the poller must not retry internally.
        assert device.read_calls == 1
        assert poller.snapshot().up is False

    def test_retries_on_next_tick_only(self):
        device = FakeDevice().fail()
        poller = Poller(device=device, interval_s=1.0)
        poller.poll_once()
        first_calls = device.read_calls
        assert first_calls == 1
        # Next tick attempts again (that is the retry boundary — not within a tick).
        poller.poll_once()
        assert device.read_calls == 2

    def test_recovers_after_failure(self):
        device = FakeDevice().fail()
        poller = Poller(device=device, interval_s=1.0)
        poller.poll_once()
        assert poller.snapshot().up is False
        device.succeed(DeviceReading(temperature_celsius=21.0))
        snap = poller.poll_once()
        assert snap.up is True
        assert snap.reading.temperature_celsius == 21.0


# --------------------------------------------------------------------------
# Construction performs no I/O (A02)
# --------------------------------------------------------------------------
class TestNoIoAtConstruction:
    def test_construction_does_not_touch_device(self):
        device = FakeDevice()
        Poller(device=device, interval_s=1.0)
        assert device.read_calls == 0

    def test_initial_cache_is_down_until_first_poll(self):
        device = FakeDevice()
        poller = Poller(device=device, interval_s=1.0)
        assert poller.snapshot().up is False
        assert poller.snapshot().reading is None


# --------------------------------------------------------------------------
# Concurrency safety (X05)
# --------------------------------------------------------------------------
class TestConcurrency:
    def test_snapshot_is_immutable(self):
        from dataclasses import FrozenInstanceError

        snap = Snapshot(up=True, reading=DeviceReading(temperature_celsius=1.0))
        with pytest.raises(FrozenInstanceError):
            snap.up = False  # type: ignore[misc]

    def test_concurrent_writer_and_reader_do_not_tear(self):
        device = FakeDevice()
        poller = Poller(device=device, interval_s=0.001)
        # Seed an initial successful snapshot so readers always see a full reading.
        device.succeed(DeviceReading(temperature_celsius=1.0))
        poller.poll_once()

        stop = threading.Event()
        observed: list[float] = []

        def writer():
            i = 0
            while not stop.is_set():
                i += 1
                device.succeed(DeviceReading(temperature_celsius=float(i % 2)))
                poller.poll_once()

        def reader():
            while not stop.is_set():
                snap = poller.snapshot()
                if snap.up and snap.reading is not None:
                    observed.append(snap.reading.temperature_celsius)

        threads = [
            threading.Thread(target=writer, daemon=True),
            threading.Thread(target=reader, daemon=True),
            threading.Thread(target=reader, daemon=True),
        ]
        for t in threads:
            t.start()
        time.sleep(0.2)
        stop.set()
        for t in threads:
            t.join(timeout=2)

        # Readers must only ever observe a whole, valid temperature value.
        assert observed, "reader observed nothing"
        assert all(v in (0.0, 1.0) for v in observed), f"torn value observed: {observed[:10]}"

    def test_cache_read_is_consistent_snapshot(self):
        cache = Cache()
        assert cache.snapshot().up is False
        cache.update(Snapshot(up=True, reading=DeviceReading(temperature_celsius=9.0)))
        snap = cache.snapshot()
        assert snap.up is True
        assert snap.reading.temperature_celsius == 9.0
