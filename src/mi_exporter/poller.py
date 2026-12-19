"""Background poller + in-memory cache (SPEC §5/§7, X01/X03/X05, A02).

A :class:`Poller` drives a :class:`Cache` with a fresh :class:`Snapshot` on
each poll tick. A device failure marks the snapshot ``up=False`` and does
**not** silently retry within a tick (X03); the loop simply tries again on the
next interval. The cache is guarded by a lock so the HTTP handler always reads
a consistent, whole snapshot (X05).
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Iterable
from dataclasses import dataclass, fields
from typing import Protocol

from mi_exporter.device import DeviceError, DeviceReading

__all__ = ["Cache", "Poller", "PollerManager", "Snapshot"]

logger = logging.getLogger(__name__)


class Device(Protocol):
    """Structural type for anything that can produce a :class:`DeviceReading`."""

    def read(self) -> DeviceReading: ...


@dataclass(frozen=True)
class Snapshot:
    """An immutable view of the latest poll result."""

    up: bool
    reading: DeviceReading | None = None
    timestamp: float | None = None


class Cache:
    """A thread-safe holder for the latest :class:`Snapshot`."""

    def __init__(self) -> None:
        """Initialize the cache with an initial ``up=False`` snapshot."""
        self._lock = threading.Lock()
        self._snapshot = Snapshot(up=False)

    def update(self, snapshot: Snapshot) -> None:
        """Atomically replace the latest snapshot under the lock."""
        with self._lock:
            self._snapshot = snapshot

    def snapshot(self) -> Snapshot:
        """Return the latest snapshot (a consistent, whole view)."""
        with self._lock:
            return self._snapshot


def _count_readings(reading: DeviceReading) -> int:
    """Count how many properties in ``reading`` have a parsed (non-None) value."""
    return sum(1 for f in fields(reading) if getattr(reading, f.name) is not None)


class Poller:
    """Runs one device read per tick and publishes a :class:`Snapshot`."""

    def __init__(
        self,
        device: Device,
        interval_s: float,
        cache: Cache | None = None,
        key: str = "",
    ) -> None:
        """Store the device, interval, cache, key and background-thread state."""
        self._device = device
        self._interval_s = interval_s
        self._cache = cache if cache is not None else Cache()
        self._key = key
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    @property
    def key(self) -> str:
        """The metric label value identifying this poller's device."""
        return self._key

    def poll_once(self) -> Snapshot:
        """Perform exactly one poll attempt and publish the resulting snapshot."""
        start = time.perf_counter()
        try:
            reading = self._device.read()
        except DeviceError as exc:
            logger.warning("device %s poll failed: %s", self._key, exc)
            snap = Snapshot(up=False, reading=None, timestamp=time.time())
        else:
            duration = time.perf_counter() - start
            logger.info(
                "device %s poll succeeded in %.3fs (%d properties)",
                self._key,
                duration,
                _count_readings(reading),
            )
            snap = Snapshot(up=True, reading=reading, timestamp=time.time())
        self._cache.update(snap)
        return snap

    def snapshot(self) -> Snapshot:
        """Return the latest cached snapshot."""
        return self._cache.snapshot()

    def start(self) -> None:
        """Start the background polling loop (no-op if already running)."""
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, daemon=True, name="mi-exporter-poller")
        self._thread.start()

    def _run(self) -> None:
        while not self._stop.is_set():
            self.poll_once()
            self._stop.wait(self._interval_s)

    def stop(self) -> None:
        """Stop the background polling loop and wait for it to finish."""
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=max(self._interval_s + 1.0, 1.0))
            self._thread = None


class PollerManager:
    """Owns one :class:`Poller` per device; each has its own :class:`Cache` (X05).

    The manager drives every poller's lifecycle together and exposes their
    latest snapshots so the HTTP layer can render one series per device.
    """

    def __init__(self, pollers: Iterable[Poller]) -> None:
        """Store the iterable of pollers as an immutable tuple."""
        self._pollers = tuple(pollers)

    def start(self) -> None:
        """Start every poller's background loop (idempotent per poller)."""
        for poller in self._pollers:
            poller.start()

    def stop(self) -> None:
        """Stop every poller's background loop."""
        for poller in self._pollers:
            poller.stop()

    def items(self) -> Iterable[tuple[str, Snapshot]]:
        """Yield ``(key, snapshot)`` for every managed poller."""
        for poller in self._pollers:
            yield poller.key, poller.snapshot()

    def all_up(self) -> bool:
        """Return True only when every managed poller's latest snapshot is up."""
        return all(poller.snapshot().up for poller in self._pollers)
