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

import logging
import re
import threading
import time
from dataclasses import FrozenInstanceError

import pytest

from mi_exporter.device import DeviceError, DeviceReading
from mi_exporter.poller import Cache, Poller, PollerManager, Snapshot

POLL_TEMP_C = 23.5
POLL_HUMIDITY_PCT = 40.0
RECOVERY_TEMP_C = 21.0
CACHE_TEMP_C = 9.0
SECOND_TICK_READS = 2


class FakeDevice:
    """Records every read; can be configured to succeed or fail."""

    def __init__(self, token: str = "0" * 32):
        """Reset the read state and store the token."""
        self.token = token
        self.read_calls = 0
        self._reading = DeviceReading(temperature_celsius=20.0)
        self._error: Exception | None = None

    def succeed(self, reading: DeviceReading | None = None) -> FakeDevice:
        """Clear any error and optionally set the reading to return."""
        self._error = None
        if reading is not None:
            self._reading = reading
        return self

    def fail(self, error: Exception | None = None) -> FakeDevice:
        """Configure the device to raise on the next read."""
        self._error = error if error is not None else DeviceError("offline")
        return self

    def read(self) -> DeviceReading:
        """Record a read and return the reading or raise the configured error."""
        self.read_calls += 1
        if self._error is not None:
            raise self._error
        return self._reading


# --------------------------------------------------------------------------
# Successful poll populates the cache (X01)
# --------------------------------------------------------------------------
class TestSuccessfulPoll:
    """A successful poll populates the cache (X01)."""

    @staticmethod
    def test_poll_once_populates_cache():
        """A successful poll populates the cache and returns the snapshot."""
        device = FakeDevice().succeed(DeviceReading(temperature_celsius=23.5, humidity_percent=40))
        poller = Poller(device=device, interval_s=1.0)
        snap = poller.poll_once()
        assert snap.up is True
        assert snap.reading is not None
        assert snap.reading.temperature_celsius == pytest.approx(POLL_TEMP_C)
        assert snap.reading.humidity_percent == pytest.approx(POLL_HUMIDITY_PCT)
        # cache reflects the same snapshot
        assert poller.snapshot().up is True
        assert poller.snapshot().reading.temperature_celsius == pytest.approx(POLL_TEMP_C)

    @staticmethod
    def test_poll_once_returns_snapshot():
        """``poll_once`` returns a ``Snapshot``."""
        device = FakeDevice().succeed()
        poller = Poller(device=device, interval_s=1.0)
        snap = poller.poll_once()
        assert isinstance(snap, Snapshot)


# --------------------------------------------------------------------------
# Device failure -> up=0, no silent retry within a tick (X03)
# --------------------------------------------------------------------------
class TestFailure:
    """A device failure sets up=0 with no silent retry within a tick (X03)."""

    @staticmethod
    def test_failure_sets_up_zero():
        """A failed poll sets up=False and clears the reading."""
        device = FakeDevice().fail()
        poller = Poller(device=device, interval_s=1.0)
        snap = poller.poll_once()
        assert snap.up is False
        assert snap.reading is None
        assert poller.snapshot().up is False

    @staticmethod
    def test_no_silent_retry_within_a_tick():
        """A failed tick performs exactly one device read."""
        device = FakeDevice().fail()
        poller = Poller(device=device, interval_s=1.0)
        poller.poll_once()
        # Exactly one attempt per tick — the poller must not retry internally.
        assert device.read_calls == 1
        assert poller.snapshot().up is False

    @staticmethod
    def test_retries_on_next_tick_only():
        """A second tick attempts the read again (retry at tick boundary)."""
        device = FakeDevice().fail()
        poller = Poller(device=device, interval_s=1.0)
        poller.poll_once()
        first_calls = device.read_calls
        assert first_calls == 1
        # Next tick attempts again (that is the retry boundary — not within a tick).
        poller.poll_once()
        assert device.read_calls == SECOND_TICK_READS

    @staticmethod
    def test_recovers_after_failure():
        """A later successful poll restores up=True."""
        device = FakeDevice().fail()
        poller = Poller(device=device, interval_s=1.0)
        poller.poll_once()
        assert poller.snapshot().up is False
        device.succeed(DeviceReading(temperature_celsius=21.0))
        snap = poller.poll_once()
        assert snap.up is True
        assert snap.reading.temperature_celsius == pytest.approx(RECOVERY_TEMP_C)


# --------------------------------------------------------------------------
# Construction performs no I/O (A02)
# --------------------------------------------------------------------------
class TestNoIoAtConstruction:
    """Constructing a poller performs no I/O (A02)."""

    @staticmethod
    def test_construction_does_not_touch_device():
        """Constructing a poller does not read the device."""
        device = FakeDevice()
        Poller(device=device, interval_s=1.0)
        assert device.read_calls == 0

    @staticmethod
    def test_initial_cache_is_down_until_first_poll():
        """The cache starts down until the first poll."""
        device = FakeDevice()
        poller = Poller(device=device, interval_s=1.0)
        assert poller.snapshot().up is False
        assert poller.snapshot().reading is None


# --------------------------------------------------------------------------
# Concurrency safety (X05)
# --------------------------------------------------------------------------
class TestConcurrency:
    """The snapshot/cache are immutable and concurrency-safe (X05)."""

    @staticmethod
    def test_snapshot_is_immutable():
        """Assigning to a snapshot field raises."""
        snap = Snapshot(up=True, reading=DeviceReading(temperature_celsius=1.0))
        with pytest.raises(FrozenInstanceError):
            snap.up = False  # type: ignore[misc]

    @staticmethod
    def test_concurrent_writer_and_reader_do_not_tear():
        """Concurrent writers and readers never observe a torn value."""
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
        assert all(v in {0.0, 1.0} for v in observed), f"torn value observed: {observed[:10]}"

    @staticmethod
    def test_cache_read_is_consistent_snapshot():
        """The cache returns the last updated snapshot."""
        cache = Cache()
        assert cache.snapshot().up is False
        cache.update(Snapshot(up=True, reading=DeviceReading(temperature_celsius=9.0)))
        snap = cache.snapshot()
        assert snap.up is True
        assert snap.reading.temperature_celsius == pytest.approx(CACHE_TEMP_C)


# --------------------------------------------------------------------------
# PollerManager (multi-device)
# --------------------------------------------------------------------------
class TestPollerManager:
    """The multi-device ``PollerManager`` aggregates per-device pollers."""

    @staticmethod
    def test_items_returns_per_device_snapshots():
        """``items`` yields one snapshot per device key."""
        dev_a = FakeDevice().succeed(DeviceReading(temperature_celsius=21.0))
        dev_b = FakeDevice().fail()
        pa = Poller(device=dev_a, interval_s=1.0, key="a")
        pb = Poller(device=dev_b, interval_s=1.0, key="b")
        pa.poll_once()
        pb.poll_once()
        mgr = PollerManager([pa, pb])
        items = dict(mgr.items())
        assert set(items) == {"a", "b"}
        assert items["a"].up is True
        assert items["b"].up is False

    @staticmethod
    def test_all_up_true_when_all_up():
        """``all_up`` is True when every device is up."""
        dev_a = FakeDevice().succeed()
        dev_b = FakeDevice().succeed()
        pa = Poller(device=dev_a, interval_s=1.0, key="a")
        pb = Poller(device=dev_b, interval_s=1.0, key="b")
        pa.poll_once()
        pb.poll_once()
        assert PollerManager([pa, pb]).all_up() is True

    @staticmethod
    def test_all_up_false_when_any_down():
        """``all_up`` is False when any device is down."""
        dev_a = FakeDevice().succeed()
        dev_b = FakeDevice().fail()
        pa = Poller(device=dev_a, interval_s=1.0, key="a")
        pb = Poller(device=dev_b, interval_s=1.0, key="b")
        pa.poll_once()
        pb.poll_once()
        assert PollerManager([pa, pb]).all_up() is False

    @staticmethod
    def test_all_up_false_when_all_down():
        """``all_up`` is False when every device is down."""
        pa = Poller(device=FakeDevice().fail(), interval_s=1.0, key="a")
        pb = Poller(device=FakeDevice().fail(), interval_s=1.0, key="b")
        pa.poll_once()
        pb.poll_once()
        assert PollerManager([pa, pb]).all_up() is False

    @staticmethod
    def test_start_stops_all():
        """``start`` runs all pollers and ``stop`` halts them."""
        dev_a = FakeDevice().succeed()
        dev_b = FakeDevice().succeed()
        pa = Poller(device=dev_a, interval_s=0.01, key="a")
        pb = Poller(device=dev_b, interval_s=0.01, key="b")
        mgr = PollerManager([pa, pb])
        mgr.start()
        time.sleep(0.05)
        assert dev_a.read_calls >= 1
        assert dev_b.read_calls >= 1
        mgr.stop()
        a_after = dev_a.read_calls
        b_after = dev_b.read_calls
        time.sleep(0.02)
        assert dev_a.read_calls == a_after
        assert dev_b.read_calls == b_after

    @staticmethod
    def test_poller_key_property():
        """``Poller.key`` reflects the supplied key."""
        p = Poller(device=FakeDevice(), interval_s=1.0, key="k")
        assert p.key == "k"

    @staticmethod
    def test_poller_default_key_empty():
        """``Poller.key`` defaults to an empty string."""
        # Backward compatibility: key defaults to "" when not supplied.
        p = Poller(device=FakeDevice(), interval_s=1.0)
        assert not p.key


# --------------------------------------------------------------------------
# Poll logging (L08: per-poll info; failures logged, no silent retry X03;
# SEC02: never log the device token)
# --------------------------------------------------------------------------
class TestPollLogging:
    """Per-poll logging: info on success, warning on failure, no token (SEC02)."""

    @staticmethod
    def test_success_logs_info_with_key(caplog):
        """A successful poll logs info including the device key."""
        device = FakeDevice().succeed()
        poller = Poller(device=device, interval_s=1.0, key="living")
        with caplog.at_level(logging.INFO, logger="mi_exporter.poller"):
            snap = poller.poll_once()
        assert snap.up is True
        assert any(r.levelno == logging.INFO and "living" in r.getMessage() for r in caplog.records)

    @staticmethod
    def test_failure_logs_warning_with_key_and_cause(caplog):
        """A failed poll logs a warning with the key and cause."""
        device = FakeDevice().fail()
        poller = Poller(device=device, interval_s=1.0, key="bedroom")
        with caplog.at_level(logging.WARNING, logger="mi_exporter.poller"):
            snap = poller.poll_once()
        assert snap.up is False  # poll_once never raises
        warns = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert warns, "no warning logged on device failure"
        msg = warns[0].getMessage()
        assert "bedroom" in msg  # device key
        assert "offline" in msg  # the cause

    @staticmethod
    def test_logs_never_contain_device_token(caplog):
        """Poll logs never contain the device token (SEC02)."""
        token = "a1b2c3d4e5f60718293a4b5c6d7e8f90"
        device = FakeDevice(token=token).fail()
        poller = Poller(device=device, interval_s=1.0, key="bedroom")
        with caplog.at_level(logging.DEBUG, logger="mi_exporter.poller"):
            poller.poll_once()
        joined = "\n".join(r.getMessage() for r in caplog.records)
        assert token not in joined  # SEC02
        assert "bedroom" in joined


# --------------------------------------------------------------------------
# Mutation-killing coverage (hard gate C08PY): edge cases that distinguish
# surviving mutants in poller.py.
# --------------------------------------------------------------------------


class TestPropertyCount:
    """``_count_readings`` reports the exact number of parsed properties."""

    @staticmethod
    def test_success_log_reports_exact_property_count(caplog):
        """A reading with one set field logs '(1 properties)' (kills 1->2, is not->is)."""
        device = FakeDevice().succeed(DeviceReading(temperature_celsius=23.5))
        poller = Poller(device=device, interval_s=1.0, key="living")
        with caplog.at_level(logging.INFO, logger="mi_exporter.poller"):
            poller.poll_once()
        infos = [r.getMessage() for r in caplog.records if r.levelno == logging.INFO]
        assert infos
        assert "(1 properties)" in infos[0]


class TestExplicitCache:
    """A caller-supplied cache must actually receive the published snapshot."""

    @staticmethod
    def test_explicit_cache_is_used():
        """An injected cache is updated by the poller (kills 'and False' mutant)."""
        cache = Cache()
        device = FakeDevice().succeed()
        Poller(device=device, interval_s=1.0, cache=cache).poll_once()
        assert cache.snapshot().up is True


class TestRunLoop:
    """The background loop must poll across multiple ticks (kills wait(None))."""

    @staticmethod
    def test_run_polls_repeatedly_across_ticks():
        """A running poller reads the device more than once (kills wait(interval)->wait(None))."""
        device = FakeDevice().succeed()
        poller = Poller(device=device, interval_s=0.001)
        try:
            poller.start()
            time.sleep(0.02)
            assert device.read_calls > 1
        finally:
            poller.stop()


class TestSnapshotTimestamp:
    """Every published snapshot carries a non-None timestamp."""

    @staticmethod
    def test_failure_snapshot_has_timestamp():
        """A failed poll still records a timestamp (kills timestamp=None/removed)."""
        device = FakeDevice().fail()
        snap = Poller(device=device, interval_s=1.0).poll_once()
        assert snap.timestamp is not None

    @staticmethod
    def test_success_snapshot_has_timestamp():
        """A successful poll records a timestamp (kills timestamp=None/removed)."""
        device = FakeDevice().succeed()
        snap = Poller(device=device, interval_s=1.0).poll_once()
        assert snap.timestamp is not None


class TestSnapshotConstruction:
    """The failure snapshot is built with an explicit ``reading=None``."""

    @staticmethod
    def test_failure_snapshot_passes_reading_none(monkeypatch):
        """Failure path passes ``reading=None`` explicitly (kills removed-kwarg mutant)."""
        recorded: list[dict] = []
        real = Snapshot

        def fake(*args, **kwargs):
            recorded.append(kwargs)
            return real(*args, **kwargs)

        monkeypatch.setattr("mi_exporter.poller.Snapshot", fake)
        Poller(device=FakeDevice().fail(), interval_s=1.0).poll_once()
        assert any("reading" in k and k["reading"] is None for k in recorded)


class TestLogMessageFormats:
    """Log messages keep their exact ``device <key>`` prefix and sane duration."""

    @staticmethod
    def test_success_log_message_prefix(caplog):
        """The success log starts with 'device ' (kills XX-prefix mutant)."""
        device = FakeDevice().succeed()
        poller = Poller(device=device, interval_s=1.0, key="living")
        with caplog.at_level(logging.INFO, logger="mi_exporter.poller"):
            poller.poll_once()
        infos = [r.getMessage() for r in caplog.records if r.levelno == logging.INFO]
        assert infos
        assert infos[0].startswith("device ")

    @staticmethod
    def test_failure_warning_message_prefix(caplog):
        """The failure warning starts with 'device ' (kills XX-prefix mutant)."""
        device = FakeDevice().fail()
        poller = Poller(device=device, interval_s=1.0, key="bedroom")
        with caplog.at_level(logging.WARNING, logger="mi_exporter.poller"):
            poller.poll_once()
        warns = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
        assert warns
        assert warns[0].startswith("device ")

    @staticmethod
    def test_success_log_reports_small_duration(caplog):
        """The success log reports a sub-second duration (kills -start->+start)."""
        device = FakeDevice().succeed()
        poller = Poller(device=device, interval_s=1.0, key="living")
        with caplog.at_level(logging.INFO, logger="mi_exporter.poller"):
            poller.poll_once()
        infos = [r.getMessage() for r in caplog.records if r.levelno == logging.INFO]
        assert infos
        m = re.search(r"succeeded in ([\d.]+)s", infos[0])
        assert m is not None
        assert float(m.group(1)) < 1.0


class TestThreadLifecycle:
    """The background thread is a daemon with a stable name; stop clears it."""

    @staticmethod
    def test_start_creates_daemon_named_thread():
        """The poller thread is a daemon named 'mi-exporter-poller' (kills daemon/name mutants)."""
        poller = Poller(device=FakeDevice().succeed(), interval_s=0.01)
        poller.start()
        try:
            thread = poller._thread
            assert thread is not None
            assert thread.daemon is True
            assert thread.name == "mi-exporter-poller"
        finally:
            poller.stop()

    @staticmethod
    def test_stop_sets_thread_to_none():
        """``stop`` clears the thread reference (kills 'is None'/'=""' mutants)."""
        poller = Poller(device=FakeDevice().succeed(), interval_s=0.01)
        poller.start()
        time.sleep(0.01)
        poller.stop()
        assert poller._thread is None

    @staticmethod
    def test_stop_joins_with_interval_bounded_timeout():
        """``stop`` joins the thread with the interval-derived timeout (kills timeout mutants)."""
        interval_s = 0.5
        poller = Poller(device=FakeDevice().succeed(), interval_s=interval_s)
        poller.start()
        real_join = poller._thread.join
        recorded: dict = {}

        def spy(timeout=None):
            recorded["timeout"] = timeout
            return real_join(timeout=timeout)

        poller._thread.join = spy
        poller.stop()
        assert recorded.get("timeout") == pytest.approx(max(interval_s + 1.0, 1.0))
