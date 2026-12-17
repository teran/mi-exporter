"""Hermetic tests for ``mi_exporter.server`` (SPEC §4/§5/§9, A02, O01).

Covers the HTTP surface served via ``prometheus-client`` NATIVE exposition
(no hand-written ``/metrics`` handler — the custom ``Collector`` is registered
in a registry and rendered by ``generate_latest``):

- ``GET /metrics`` exposes the SPEC §9 device gauges via the custom
  ``DeviceCollector`` (native exposition, text/plain).
- ``GET /healthz`` / ``GET /readyz`` are served by the internal handler.
- A scrape NEVER blocks on the device — it reads the poller's in-memory cache
  and never calls ``device.read()`` (A02).

All servers bind to 127.0.0.1 on an ephemeral port; no external network, no
real device (T03). A fresh ``CollectorRegistry`` is used per test to avoid
cross-test pollution of the global default registry.
"""

from __future__ import annotations

import threading
from contextlib import contextmanager
from http.server import ThreadingHTTPServer
from urllib.request import urlopen

import pytest
from prometheus_client import CollectorRegistry, generate_latest

from mi_exporter.device import DeviceError, DeviceReading
from mi_exporter.poller import Poller
from mi_exporter.server import (
    DeviceCollector,
    make_internal_handler,
    make_metrics_handler,
    register_metrics,
)

SPEC_METRICS = {
    "mi_exporter_up",
    "mi_exporter_temperature_celsius",
    "mi_exporter_humidity_percent",
    "mi_exporter_pm25_density_ugm3",
    "mi_exporter_filter_life_percent",
    "mi_exporter_filter_used_hours",
    "mi_exporter_motor_speed_rpm",
    "mi_exporter_aqi_state",
    "mi_exporter_power",
    "mi_exporter_mode",
    "mi_exporter_fault",
    "mi_exporter_use_time_hours",
}


class FakeDevice:
    def __init__(self):
        self.read_calls = 0
        self._reading = DeviceReading(temperature_celsius=20.0)
        self._error: Exception | None = None

    def succeed(self, reading: DeviceReading | None = None) -> FakeDevice:
        self._error = None
        if reading is not None:
            self._reading = reading
        return self

    def fail(self) -> FakeDevice:
        self._error = DeviceError("offline")
        return self

    def read(self) -> DeviceReading:
        self.read_calls += 1
        if self._error is not None:
            raise self._error
        return self._reading


@pytest.fixture
def registry():
    """Return a fresh, isolated :class:`CollectorRegistry` for the test."""
    return CollectorRegistry()


@contextmanager
def serve(handler_cls):
    """Serve ``handler_cls`` on an ephemeral loopback port, yielding its URL."""
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        host, port = server.server_address
        yield f"http://{host}:{port}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def body(url: str) -> tuple[int, str, dict]:
    """Fetch ``url`` and return ``(status, decoded_text, headers)``."""
    with urlopen(url) as resp:
        data = resp.read().decode("utf-8")
        return resp.status, data, dict(resp.headers)


def metric_lines(text: str) -> set[str]:
    """Return the non-comment (sample) lines of a Prometheus exposition."""
    return {ln for ln in text.splitlines() if ln and not ln.startswith("#")}


def get_value(registry: CollectorRegistry, name: str) -> float:
    """Return the value of the named metric from ``registry``, else raise."""
    text = generate_latest(registry).decode("utf-8")
    for ln in metric_lines(text):
        metric, _, value = ln.partition(" ")
        if metric == name:
            return float(value)
    raise AssertionError(f"metric {name!r} not found in exposition:\n{text}")


# --------------------------------------------------------------------------
# DeviceCollector exposes the SPEC §9 surface (native exposition)
# --------------------------------------------------------------------------
class TestDeviceCollector:
    def test_registers_all_spec_metrics(self, registry):
        device = FakeDevice().succeed(
            DeviceReading(
                temperature_celsius=23.5,
                humidity_percent=41,
                pm25_density_ugm3=12,
                filter_life_percent=87,
                filter_used_hours=120.5,
                motor_speed_rpm=650,
                aqi_state=1,
                power=1,
                mode=2,
                fault=0,
                use_time_hours=98,
            )
        )
        poller = Poller(device=device, interval_s=1.0)
        poller.poll_once()
        register_metrics(poller, registry=registry)

        text = generate_latest(registry).decode("utf-8")
        names = {ln.split(" ")[0] for ln in metric_lines(text)}
        assert names >= SPEC_METRICS

        assert get_value(registry, "mi_exporter_up") == 1.0
        assert get_value(registry, "mi_exporter_temperature_celsius") == 23.5
        assert get_value(registry, "mi_exporter_humidity_percent") == 41.0
        assert get_value(registry, "mi_exporter_pm25_density_ugm3") == 12.0
        assert get_value(registry, "mi_exporter_filter_used_hours") == 120.5
        assert get_value(registry, "mi_exporter_motor_speed_rpm") == 650.0
        assert get_value(registry, "mi_exporter_aqi_state") == 1.0

    def test_up_zero_when_poll_failed(self, registry):
        device = FakeDevice().fail()
        poller = Poller(device=device, interval_s=1.0)
        poller.poll_once()
        register_metrics(poller, registry=registry)
        assert get_value(registry, "mi_exporter_up") == 0.0

    def test_metric_families_have_help_text(self, registry):
        device = FakeDevice().succeed()
        poller = Poller(device=device, interval_s=1.0)
        poller.poll_once()
        register_metrics(poller, registry=registry)
        text = generate_latest(registry).decode("utf-8")
        assert "# HELP mi_exporter_temperature_celsius" in text
        assert "# TYPE mi_exporter_temperature_celsius gauge" in text

    def test_none_metrics_render_as_zero(self, registry):
        # A reading that leaves a metric unset (None) must render as 0.0
        # (server._gauge_value returns 0.0 when the value is None).
        device = FakeDevice().succeed(DeviceReading(temperature_celsius=22.0))
        poller = Poller(device=device, interval_s=1.0)
        poller.poll_once()
        register_metrics(poller, registry=registry)
        # pm25_density_ugm3 is None in this reading -> must be 0.0
        assert get_value(registry, "mi_exporter_pm25_density_ugm3") == 0.0
        # a set value is unaffected
        assert get_value(registry, "mi_exporter_temperature_celsius") == 22.0


# --------------------------------------------------------------------------
# /metrics served via native exposition (no hand-written handler)
# --------------------------------------------------------------------------
class TestMetricsEndpoint:
    def test_metrics_endpoint_serves_gauges(self, registry):
        device = FakeDevice().succeed(DeviceReading(temperature_celsius=22.0, humidity_percent=44))
        poller = Poller(device=device, interval_s=1.0)
        poller.poll_once()
        register_metrics(poller, registry=registry)

        handler = make_metrics_handler(registry)
        with serve(handler) as base:
            status, text, headers = body(f"{base}/metrics")

        assert status == 200
        assert headers["Content-Type"].startswith("text/plain")
        lines = metric_lines(text)
        assert "mi_exporter_up 1.0" in lines
        assert "mi_exporter_temperature_celsius 22.0" in lines
        assert "mi_exporter_humidity_percent 44.0" in lines

    def test_metrics_returns_404_for_unknown_path(self, registry):
        device = FakeDevice().succeed()
        poller = Poller(device=device, interval_s=1.0)
        poller.poll_once()
        register_metrics(poller, registry=registry)
        handler = make_metrics_handler(registry)
        with serve(handler) as base:
            try:
                body(f"{base}/nope")
                raise AssertionError("expected 404")
            except Exception as exc:  # urllib raises HTTPError on 4xx
                assert "404" in str(exc)


# --------------------------------------------------------------------------
# Scrape never blocks on / touches the device (A02)
# --------------------------------------------------------------------------
class TestScrapeDoesNotBlock:
    def test_scrape_reads_cache_not_device(self, registry):
        device = FakeDevice().succeed(DeviceReading(temperature_celsius=18.0))
        poller = Poller(device=device, interval_s=1.0)
        poller.poll_once()
        before = device.read_calls
        register_metrics(poller, registry=registry)

        handler = make_metrics_handler(registry)
        with serve(handler) as base:
            for _ in range(3):
                _, text, _ = body(f"{base}/metrics")
                assert "mi_exporter_temperature_celsius 18.0" in metric_lines(text)

        # Serving /metrics must not have caused any further device reads.
        assert device.read_calls == before


# --------------------------------------------------------------------------
# Internal probes: /healthz, /readyz
# --------------------------------------------------------------------------
class TestInternalEndpoints:
    def test_healthz_ok(self):
        device = FakeDevice().succeed()
        poller = Poller(device=device, interval_s=1.0)
        handler = make_internal_handler(poller)
        with serve(handler) as base:
            status, text, _ = body(f"{base}/healthz")
        assert status == 200
        assert text == "ok"

    def test_readyz_ok_when_up(self):
        device = FakeDevice().succeed()
        poller = Poller(device=device, interval_s=1.0)
        poller.poll_once()
        handler = make_internal_handler(poller)
        with serve(handler) as base:
            status, _, _ = body(f"{base}/readyz")
        assert status == 200

    def test_readyz_503_when_down(self):
        device = FakeDevice().fail()
        poller = Poller(device=device, interval_s=1.0)
        poller.poll_once()
        handler = make_internal_handler(poller)
        with serve(handler) as base:
            try:
                body(f"{base}/readyz")
                raise AssertionError("expected 503")
            except Exception as exc:
                assert "503" in str(exc)

    def test_internal_404_for_unknown_path(self):
        device = FakeDevice().succeed()
        poller = Poller(device=device, interval_s=1.0)
        handler = make_internal_handler(poller)
        with serve(handler) as base:
            try:
                body(f"{base}/other")
                raise AssertionError("expected 404")
            except Exception as exc:
                assert "404" in str(exc)


# --------------------------------------------------------------------------
# register_metrics returns a Collector (custom Collector contract)
# --------------------------------------------------------------------------
class TestRegistration:
    def test_register_metrics_returns_device_collector(self, registry):
        device = FakeDevice().succeed()
        poller = Poller(device=device, interval_s=1.0)
        collector = register_metrics(poller, registry=registry)
        assert isinstance(collector, DeviceCollector)
