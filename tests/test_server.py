"""Hermetic tests for ``mi_exporter.server`` (SPEC §4/§5/§9, A02, O01).

Covers the HTTP surface served via ``prometheus-client`` NATIVE exposition
(no hand-written ``/metrics`` handler — the custom ``Collector`` is registered
in a registry and rendered by ``generate_latest``):

- ``GET /metrics`` exposes the SPEC §9 device gauges via the custom
  ``DeviceCollector`` (native exposition, text/plain).
- Every gauge family AND ``mi_exporter_up`` carry a ``device`` label.
- Multi-device: two devices with distinct values, both present; a failing
  device only zeroes its own ``mi_exporter_up`` and makes ``/readyz`` 503.
- ``GET /healthz`` / ``GET /readyz`` are served by the internal handler.
- A scrape NEVER blocks on the device — it reads the poller's in-memory cache
  and never calls ``device.read()`` (A02).

All servers bind to 127.0.0.1 on an ephemeral port; no external network, no
real device (T03). A fresh ``CollectorRegistry`` is used per test.
"""

from __future__ import annotations

import threading
from contextlib import contextmanager
from http.server import ThreadingHTTPServer
from urllib.request import urlopen

import pytest
from prometheus_client import CollectorRegistry, generate_latest

from mi_exporter.device import DeviceError, DeviceReading, MiDevice
from mi_exporter.poller import Poller, PollerManager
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


def make_manager(*items):
    """Build a PollerManager from (key, FakeDevice) pairs, polling each once."""
    pollers = []
    for key, device in items:
        p = Poller(device=device, interval_s=1.0, key=key)
        p.poll_once()
        pollers.append(p)
    return PollerManager(pollers)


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


def parse_sample(line: str) -> tuple[str, dict[str, str], float]:
    """Parse one sample line into (metric_name, labels, value).

    Handles both labeled lines (``mi_exporter_up{device="x"} 1.0``) and
    unlabeled lines (``mi_exporter_up 1.0``).
    """
    head, _, value = line.rpartition(" ")
    if "{" in head:
        name, labels_part = head.split("{", 1)
        labels_part = labels_part.rstrip("}")
        labels: dict[str, str] = {}
        for pair in labels_part.split(","):
            if not pair:
                continue
            k, _, v = pair.partition("=")
            labels[k] = v.strip('"')
    else:
        name = head
        labels = {}
    return name, labels, float(value)


def get_value(
    registry: CollectorRegistry, name: str, labels: dict[str, str] | None = None
) -> float:
    """Return the value of the named metric (optionally filtered by labels)."""
    text = generate_latest(registry).decode("utf-8")
    found: list[float] = []
    for ln in metric_lines(text):
        mname, mlabels, value = parse_sample(ln)
        if mname == name and (labels is None or mlabels == labels):
            found.append(value)
    if not found:
        raise AssertionError(f"metric {name!r} labels={labels!r} not found:\n{text}")
    assert len(found) == 1, f"metric {name!r} labels={labels!r} matched {len(found)}: {found}"
    return found[0]


def sample_values(text: str) -> dict[tuple[str, str], float]:
    """Map ``(metric_name, device_label)`` -> value for every sample in ``text``."""
    out: dict[tuple[str, str], float] = {}
    for ln in metric_lines(text):
        name, labels, value = parse_sample(ln)
        out[(name, labels.get("device", ""))] = value
    return out


def has_sample(text: str, name: str, labels: dict[str, str] | None = None) -> bool:
    """Return True when a sample for ``name`` (optionally by labels) exists."""
    for ln in metric_lines(text):
        mname, mlabels, _ = parse_sample(ln)
        if mname == name and (labels is None or mlabels == labels):
            return True
    return False


def _full_reading() -> DeviceReading:
    """Return a reading with every SPEC §9 property present (non-None)."""
    return DeviceReading(
        temperature_celsius=20.0,
        humidity_percent=40,
        pm25_density_ugm3=10,
        filter_life_percent=80,
        filter_used_hours=100.0,
        motor_speed_rpm=600,
        aqi_state=2,
        power=1,
        mode=2,
        fault=0,
        use_time_hours=50,
    )


# --------------------------------------------------------------------------
# DeviceCollector exposes the SPEC §9 surface (native exposition, device label)
# --------------------------------------------------------------------------
class TestDeviceCollector:
    def test_registers_all_spec_metrics_with_device_label(self, registry):
        mgr = make_manager(
            (
                "living",
                FakeDevice().succeed(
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
                ),
            )
        )
        register_metrics(mgr, registry=registry)

        text = generate_latest(registry).decode("utf-8")
        names = {parse_sample(ln)[0] for ln in metric_lines(text)}
        assert names >= SPEC_METRICS

        assert get_value(registry, "mi_exporter_up", labels={"device": "living"}) == 1.0
        assert (
            get_value(registry, "mi_exporter_temperature_celsius", labels={"device": "living"})
            == 23.5
        )
        assert (
            get_value(registry, "mi_exporter_humidity_percent", labels={"device": "living"}) == 41.0
        )
        assert (
            get_value(registry, "mi_exporter_pm25_density_ugm3", labels={"device": "living"})
            == 12.0
        )
        assert (
            get_value(registry, "mi_exporter_filter_used_hours", labels={"device": "living"})
            == 120.5
        )
        assert (
            get_value(registry, "mi_exporter_motor_speed_rpm", labels={"device": "living"}) == 650.0
        )
        assert get_value(registry, "mi_exporter_aqi_state", labels={"device": "living"}) == 1.0

    def test_up_zero_when_poll_failed(self, registry):
        mgr = make_manager(("bedroom", FakeDevice().fail()))
        register_metrics(mgr, registry=registry)
        assert get_value(registry, "mi_exporter_up", labels={"device": "bedroom"}) == 0.0

    def test_metric_families_have_help_text(self, registry):
        mgr = make_manager(("living", FakeDevice().succeed(_full_reading())))
        register_metrics(mgr, registry=registry)
        text = generate_latest(registry).decode("utf-8")
        assert (
            "# HELP mi_exporter_temperature_celsius "
            "Device property temperature_celsius (omitted when unavailable)."
        ) in text
        assert "# TYPE mi_exporter_temperature_celsius gauge" in text

    def test_none_metric_is_absent(self, registry):
        mgr = make_manager(
            ("living", FakeDevice().succeed(DeviceReading(temperature_celsius=22.0)))
        )
        register_metrics(mgr, registry=registry)
        text = generate_latest(registry).decode("utf-8")
        vals = sample_values(text)
        # A None property emits NO sample at all (not 0.0).
        assert ("mi_exporter_pm25_density_ugm3", "living") not in vals
        # A present property still renders.
        assert vals[("mi_exporter_temperature_celsius", "living")] == 22.0

    def test_up_device_omits_only_none_property(self, registry):
        mgr = make_manager(
            (
                "living",
                FakeDevice().succeed(DeviceReading(temperature_celsius=22.0, humidity_percent=40)),
            )
        )
        register_metrics(mgr, registry=registry)
        text = generate_latest(registry).decode("utf-8")
        vals = sample_values(text)
        # Present properties are kept...
        assert vals[("mi_exporter_temperature_celsius", "living")] == 22.0
        assert vals[("mi_exporter_humidity_percent", "living")] == 40.0
        # ...None properties are omitted (not zeroed)...
        assert ("mi_exporter_pm25_density_ugm3", "living") not in vals
        assert ("mi_exporter_filter_life_percent", "living") not in vals
        # ...and the availability signal is still emitted.
        assert vals[("mi_exporter_up", "living")] == 1.0

    def test_enum_metrics_have_legend_help(self, registry):
        mgr = make_manager(
            (
                "living",
                FakeDevice().succeed(
                    DeviceReading(aqi_state=1, power=1, mode=2, fault=0, temperature_celsius=22.0)
                ),
            )
        )
        register_metrics(mgr, registry=registry)
        text = generate_latest(registry).decode("utf-8")
        assert (
            "# HELP mi_exporter_mode Device property mode "
            "(mode 0=Auto, 1=Silent, 2=Favorite, 3=Fan)."
        ) in text
        assert ("# HELP mi_exporter_power Device property power (power state 0=off, 1=on).") in text
        assert "# HELP mi_exporter_aqi_state" in text
        assert "# HELP mi_exporter_fault" in text
        # Non-enum keeps the generic help (omitted-when-unavailable).
        assert "# HELP mi_exporter_temperature_celsius" in text

    def test_every_gauge_carries_device_label(self, registry):
        mgr = make_manager(("x", FakeDevice().succeed(_full_reading())))
        register_metrics(mgr, registry=registry)
        text = generate_latest(registry).decode("utf-8")
        labeled = {parse_sample(ln)[0] for ln in metric_lines(text)}
        # Every emitted sample line must carry the device label.
        for ln in metric_lines(text):
            assert '{device="x"}' in ln, f"missing device label on: {ln}"
        assert labeled >= SPEC_METRICS

    def test_unmapped_model_exposes_only_up(self, registry):
        # An unmapped device produces an empty reading (all None); the collector
        # must expose availability only — no property gauge samples.
        mgr = make_manager(("feeder", FakeDevice().succeed(DeviceReading())))
        register_metrics(mgr, registry=registry)
        text = generate_latest(registry).decode("utf-8")
        vals = sample_values(text)
        assert vals[("mi_exporter_up", "feeder")] == 1.0
        for name in SPEC_METRICS - {"mi_exporter_up"}:
            assert (name, "feeder") not in vals, f"unexpected property sample {name}"

    def test_mb3_device_still_exposes_all_gauges(self, registry):
        mgr = make_manager(("purifier", FakeDevice().succeed(_full_reading())))
        register_metrics(mgr, registry=registry)
        text = generate_latest(registry).decode("utf-8")
        names = {parse_sample(ln)[0] for ln in metric_lines(text)}
        assert names >= SPEC_METRICS

    def test_gauge_attrs_derived_from_all_metric_names(self):
        from mi_exporter.device import all_metric_names
        from mi_exporter.server import _GAUGE_ATTRS

        assert {attr for _, attr in _GAUGE_ATTRS} == set(all_metric_names())
        assert len(_GAUGE_ATTRS) == 11


# --------------------------------------------------------------------------
# Multi-device
# --------------------------------------------------------------------------
class TestMultiDevice:
    def test_two_devices_distinct_values_both_present(self, registry):
        mgr = make_manager(
            (
                "living",
                FakeDevice().succeed(DeviceReading(temperature_celsius=22.0, humidity_percent=40)),
            ),
            (
                "bedroom",
                FakeDevice().succeed(DeviceReading(temperature_celsius=19.0, humidity_percent=35)),
            ),
        )
        register_metrics(mgr, registry=registry)
        assert get_value(registry, "mi_exporter_up", labels={"device": "living"}) == 1.0
        assert get_value(registry, "mi_exporter_up", labels={"device": "bedroom"}) == 1.0
        assert (
            get_value(registry, "mi_exporter_temperature_celsius", labels={"device": "living"})
            == 22.0
        )
        assert (
            get_value(registry, "mi_exporter_temperature_celsius", labels={"device": "bedroom"})
            == 19.0
        )
        assert (
            get_value(registry, "mi_exporter_humidity_percent", labels={"device": "living"}) == 40.0
        )
        assert (
            get_value(registry, "mi_exporter_humidity_percent", labels={"device": "bedroom"})
            == 35.0
        )

    def test_one_failing_only_its_up_is_zero(self, registry):
        mgr = make_manager(
            ("living", FakeDevice().succeed(DeviceReading(temperature_celsius=22.0))),
            ("bedroom", FakeDevice().fail()),
        )
        register_metrics(mgr, registry=registry)
        text = generate_latest(registry).decode("utf-8")
        vals = sample_values(text)
        # Healthy device: full data.
        assert vals[("mi_exporter_up", "living")] == 1.0
        assert vals[("mi_exporter_temperature_celsius", "living")] == 22.0
        # Failing device emits ONLY its availability signal as 0.0...
        assert vals[("mi_exporter_up", "bedroom")] == 0.0
        # ...and NO property gauges at all (omitted, not zeroed).
        assert ("mi_exporter_temperature_celsius", "bedroom") not in vals


# --------------------------------------------------------------------------
# /metrics served via native exposition (no hand-written handler)
# --------------------------------------------------------------------------
class TestMetricsEndpoint:
    def test_metrics_endpoint_serves_gauges(self, registry):
        mgr = make_manager(
            (
                "living",
                FakeDevice().succeed(DeviceReading(temperature_celsius=22.0, humidity_percent=44)),
            )
        )
        register_metrics(mgr, registry=registry)

        handler = make_metrics_handler(registry)
        with serve(handler) as base:
            status, text, headers = body(f"{base}/metrics")

        assert status == 200
        assert headers["Content-Type"].startswith("text/plain")
        vals = sample_values(text)
        assert vals[("mi_exporter_up", "living")] == 1.0
        assert vals[("mi_exporter_temperature_celsius", "living")] == 22.0
        assert vals[("mi_exporter_humidity_percent", "living")] == 44.0

    def test_metrics_returns_404_for_unknown_path(self, registry):
        mgr = make_manager(("living", FakeDevice().succeed()))
        register_metrics(mgr, registry=registry)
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
        mgr = make_manager(("living", device))
        before = device.read_calls
        register_metrics(mgr, registry=registry)

        handler = make_metrics_handler(registry)
        with serve(handler) as base:
            for _ in range(3):
                _, text, _ = body(f"{base}/metrics")
                assert sample_values(text)[("mi_exporter_temperature_celsius", "living")] == 18.0

        # Serving /metrics must not have caused any further device reads.
        assert device.read_calls == before


# --------------------------------------------------------------------------
# Internal probes: /healthz, /readyz
# --------------------------------------------------------------------------
class TestInternalEndpoints:
    def test_healthz_ok(self):
        mgr = make_manager(("a", FakeDevice().succeed()))
        handler = make_internal_handler(mgr)
        with serve(handler) as base:
            status, text, _ = body(f"{base}/healthz")
        assert status == 200
        assert text == "ok"

    def test_readyz_ok_when_all_up(self):
        mgr = make_manager(
            ("a", FakeDevice().succeed()),
            ("b", FakeDevice().succeed()),
        )
        handler = make_internal_handler(mgr)
        with serve(handler) as base:
            status, _, _ = body(f"{base}/readyz")
        assert status == 200

    def test_readyz_503_when_any_down(self):
        mgr = make_manager(
            ("a", FakeDevice().succeed()),
            ("b", FakeDevice().fail()),
        )
        handler = make_internal_handler(mgr)
        with serve(handler) as base:
            try:
                body(f"{base}/readyz")
                raise AssertionError("expected 503")
            except Exception as exc:
                assert "503" in str(exc)

    def test_readyz_503_when_down(self):
        mgr = make_manager(("a", FakeDevice().fail()))
        handler = make_internal_handler(mgr)
        with serve(handler) as base:
            try:
                body(f"{base}/readyz")
                raise AssertionError("expected 503")
            except Exception as exc:
                assert "503" in str(exc)

    def test_internal_404_for_unknown_path(self):
        mgr = make_manager(("a", FakeDevice().succeed()))
        handler = make_internal_handler(mgr)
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
        mgr = make_manager(("a", FakeDevice().succeed()))
        collector = register_metrics(mgr, registry=registry)
        assert isinstance(collector, DeviceCollector)


# --------------------------------------------------------------------------
# Unmapped model end-to-end: MiDevice -> Poller -> exposition (SPEC §9)
# --------------------------------------------------------------------------
class TestUnmappedModelEndToEnd:
    def test_unmapped_model_exposes_only_up_through_full_path(self, registry, monkeypatch):
        import mi_exporter.device as device_module

        # miio is the network boundary; stub it so construction is hermetic.
        monkeypatch.setattr(device_module, "AirPurifierMiot", lambda *a, **k: object())

        dev = MiDevice(ip="1.2.3.4", token="c" * 32, model="chihuahua.petfeeder.v1")
        mgr = make_manager(("feeder", dev))
        register_metrics(mgr, registry=registry)
        text = generate_latest(registry).decode("utf-8")
        vals = sample_values(text)
        assert vals[("mi_exporter_up", "feeder")] == 1.0
        for name in SPEC_METRICS - {"mi_exporter_up"}:
            assert (name, "feeder") not in vals
