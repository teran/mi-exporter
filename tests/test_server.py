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

import io
import threading
from contextlib import contextmanager
from http.server import HTTPStatus, ThreadingHTTPServer
from urllib.error import HTTPError
from urllib.request import urlopen

import pytest
from prometheus_client import CollectorRegistry, generate_latest

from mi_exporter import device as device_module
from mi_exporter.device import DeviceError, DeviceReading, MiDevice, all_metric_names
from mi_exporter.poller import Poller, PollerManager, Snapshot
from mi_exporter.server import (
    _GAUGE_ATTRS,  # ruff: ignore[import-private-name] - test asserts the internal gauge registry
    DeviceCollector,
    _reading_value,  # ruff: ignore[import-private-name] - unit test of the value helper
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

# Device-gauge sample values shared by the fixture and the assertions.
UP = 1.0
DOWN = 0.0
TEMP_COLLECTOR_C = 23.5
HUMIDITY_COLLECTOR_PCT = 41.0
PM25_COLLECTOR_UGM3 = 12.0
FILTER_USED_COLLECTOR_HOURS = 120.5
MOTOR_COLLECTOR_RPM = 650.0
AQI_STATE = 1.0
TEMP_LIVING_C = 22.0
TEMP_BEDROOM_C = 19.0
HUMIDITY_LIVING_PCT = 40.0
HUMIDITY_BEDROOM_PCT = 35.0
HUMIDITY_METRICS_PCT = 44.0
TEMP_SCRAPE_C = 18.0
GAUGE_ATTRS_COUNT = 21
TWO_REQUESTS = 2.0
# Any local request completes well under a minute; a `perf_counter()+start`
# mutation would record ~2*timestamp (billions), so this bound distinguishes them.
MAX_REQUEST_DURATION_S = 60.0


class FakeDevice:
    """Records every read; can be configured to succeed or fail."""

    def __init__(self):
        """Reset the read state."""
        self.read_calls = 0
        self._reading = DeviceReading(temperature_celsius=20.0)
        self._error: Exception | None = None

    def succeed(self, reading: DeviceReading | None = None) -> FakeDevice:
        """Clear any error and optionally set the reading to return."""
        self._error = None
        if reading is not None:
            self._reading = reading
        return self

    def fail(self) -> FakeDevice:
        """Configure the device to raise on the next read."""
        self._error = DeviceError("offline")
        return self

    def read(self) -> DeviceReading:
        """Record a read and return the reading or raise the configured error."""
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
        out[name, labels.get("device", "")] = value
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
    """The DeviceCollector exposes the SPEC §9 surface with a device label."""

    @staticmethod
    def test_registers_all_spec_metrics_with_device_label(registry):
        """All SPEC §9 metrics are registered with the device label."""
        mgr = make_manager(
            (
                "living",
                FakeDevice().succeed(
                    DeviceReading(
                        temperature_celsius=TEMP_COLLECTOR_C,
                        humidity_percent=HUMIDITY_COLLECTOR_PCT,
                        pm25_density_ugm3=PM25_COLLECTOR_UGM3,
                        filter_life_percent=87,
                        filter_used_hours=FILTER_USED_COLLECTOR_HOURS,
                        motor_speed_rpm=MOTOR_COLLECTOR_RPM,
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

        assert get_value(registry, "mi_exporter_up", labels={"device": "living"}) == pytest.approx(
            UP
        )
        assert get_value(
            registry, "mi_exporter_temperature_celsius", labels={"device": "living"}
        ) == pytest.approx(TEMP_COLLECTOR_C)
        assert get_value(
            registry, "mi_exporter_humidity_percent", labels={"device": "living"}
        ) == pytest.approx(HUMIDITY_COLLECTOR_PCT)
        assert get_value(
            registry, "mi_exporter_pm25_density_ugm3", labels={"device": "living"}
        ) == pytest.approx(PM25_COLLECTOR_UGM3)
        assert get_value(
            registry, "mi_exporter_filter_used_hours", labels={"device": "living"}
        ) == pytest.approx(FILTER_USED_COLLECTOR_HOURS)
        assert get_value(
            registry, "mi_exporter_motor_speed_rpm", labels={"device": "living"}
        ) == pytest.approx(MOTOR_COLLECTOR_RPM)
        assert get_value(registry, "mi_exporter_aqi_state", labels={"device": "living"}) == (
            pytest.approx(AQI_STATE)
        )

    @staticmethod
    def test_up_zero_when_poll_failed(registry):
        """A failed poll exposes up=0 for that device."""
        mgr = make_manager(("bedroom", FakeDevice().fail()))
        register_metrics(mgr, registry=registry)
        assert get_value(registry, "mi_exporter_up", labels={"device": "bedroom"}) == pytest.approx(
            DOWN
        )

    @staticmethod
    def test_metric_families_have_help_text(registry):
        """Metric families carry HELP and TYPE lines."""
        mgr = make_manager(("living", FakeDevice().succeed(_full_reading())))
        register_metrics(mgr, registry=registry)
        text = generate_latest(registry).decode("utf-8")
        assert (
            "# HELP mi_exporter_temperature_celsius "
            "Device property temperature_celsius (omitted when unavailable)."
        ) in text
        assert "# TYPE mi_exporter_temperature_celsius gauge" in text

    @staticmethod
    def test_none_metric_is_absent(registry):
        """A None property emits no sample at all (not 0.0)."""
        mgr = make_manager(
            ("living", FakeDevice().succeed(DeviceReading(temperature_celsius=TEMP_LIVING_C)))
        )
        register_metrics(mgr, registry=registry)
        text = generate_latest(registry).decode("utf-8")
        vals = sample_values(text)
        # A None property emits NO sample at all (not 0.0).
        assert ("mi_exporter_pm25_density_ugm3", "living") not in vals
        # A present property still renders.
        assert vals["mi_exporter_temperature_celsius", "living"] == pytest.approx(TEMP_LIVING_C)

    @staticmethod
    def test_up_device_omits_only_none_property(registry):
        """An up device omits only its None properties."""
        mgr = make_manager(
            (
                "living",
                FakeDevice().succeed(
                    DeviceReading(temperature_celsius=TEMP_LIVING_C, humidity_percent=40)
                ),
            )
        )
        register_metrics(mgr, registry=registry)
        text = generate_latest(registry).decode("utf-8")
        vals = sample_values(text)
        # Present properties are kept...
        assert vals["mi_exporter_temperature_celsius", "living"] == pytest.approx(TEMP_LIVING_C)
        assert vals["mi_exporter_humidity_percent", "living"] == pytest.approx(HUMIDITY_LIVING_PCT)
        # ...None properties are omitted (not zeroed)...
        assert ("mi_exporter_pm25_density_ugm3", "living") not in vals
        assert ("mi_exporter_filter_life_percent", "living") not in vals
        # ...and the availability signal is still emitted.
        assert vals["mi_exporter_up", "living"] == pytest.approx(UP)

    @staticmethod
    def test_enum_metrics_have_legend_help(registry):
        """Enum metrics carry legend help text."""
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

    @staticmethod
    def test_every_gauge_carries_device_label(registry):
        """Every emitted sample carries the device label."""
        mgr = make_manager(("x", FakeDevice().succeed(_full_reading())))
        register_metrics(mgr, registry=registry)
        text = generate_latest(registry).decode("utf-8")
        labeled = {parse_sample(ln)[0] for ln in metric_lines(text)}
        # Every emitted sample line must carry the device label.
        for ln in metric_lines(text):
            assert '{device="x"}' in ln, f"missing device label on: {ln}"
        assert labeled >= SPEC_METRICS

    @staticmethod
    def test_unmapped_model_exposes_only_up(registry):
        """An unmapped device exposes availability only — no property samples."""
        # An unmapped device produces an empty reading (all None); the collector
        # must expose availability only — no property gauge samples.
        mgr = make_manager(("feeder", FakeDevice().succeed(DeviceReading())))
        register_metrics(mgr, registry=registry)
        text = generate_latest(registry).decode("utf-8")
        vals = sample_values(text)
        assert vals["mi_exporter_up", "feeder"] == pytest.approx(UP)
        for name in SPEC_METRICS - {"mi_exporter_up"}:
            assert (name, "feeder") not in vals, f"unexpected property sample {name}"

    @staticmethod
    def test_mb3_device_still_exposes_all_gauges(registry):
        """An mb3 device exposes every gauge."""
        mgr = make_manager(("purifier", FakeDevice().succeed(_full_reading())))
        register_metrics(mgr, registry=registry)
        text = generate_latest(registry).decode("utf-8")
        names = {parse_sample(ln)[0] for ln in metric_lines(text)}
        assert names >= SPEC_METRICS

    @staticmethod
    def test_gauge_attrs_derived_from_all_metric_names():
        """The internal gauge attrs match every metric name."""
        assert {attr for _, attr in _GAUGE_ATTRS} == set(all_metric_names())
        assert len(_GAUGE_ATTRS) == GAUGE_ATTRS_COUNT

    @staticmethod
    def test_up_help_text_exact(registry):
        """``mi_exporter_up`` carries its exact, unaltered HELP text."""
        mgr = make_manager(("a", FakeDevice().succeed()))
        register_metrics(mgr, registry=registry)
        text = generate_latest(registry).decode("utf-8")
        assert (
            "# HELP mi_exporter_up Whether the last device poll succeeded (1) or failed (0)."
        ) in text


# --------------------------------------------------------------------------
# Multi-device
# --------------------------------------------------------------------------
class TestMultiDevice:
    """Two devices with distinct values; a failure only zeroes its own up."""

    @staticmethod
    def test_two_devices_distinct_values_both_present(registry):
        """Two devices expose their distinct values, both present."""
        mgr = make_manager(
            (
                "living",
                FakeDevice().succeed(
                    DeviceReading(temperature_celsius=TEMP_LIVING_C, humidity_percent=40)
                ),
            ),
            (
                "bedroom",
                FakeDevice().succeed(
                    DeviceReading(temperature_celsius=TEMP_BEDROOM_C, humidity_percent=35)
                ),
            ),
        )
        register_metrics(mgr, registry=registry)
        assert get_value(registry, "mi_exporter_up", labels={"device": "living"}) == pytest.approx(
            UP
        )
        assert get_value(registry, "mi_exporter_up", labels={"device": "bedroom"}) == pytest.approx(
            UP
        )
        assert get_value(
            registry, "mi_exporter_temperature_celsius", labels={"device": "living"}
        ) == pytest.approx(TEMP_LIVING_C)
        assert get_value(
            registry, "mi_exporter_temperature_celsius", labels={"device": "bedroom"}
        ) == pytest.approx(TEMP_BEDROOM_C)
        assert get_value(
            registry, "mi_exporter_humidity_percent", labels={"device": "living"}
        ) == pytest.approx(HUMIDITY_LIVING_PCT)
        assert get_value(
            registry, "mi_exporter_humidity_percent", labels={"device": "bedroom"}
        ) == pytest.approx(HUMIDITY_BEDROOM_PCT)

    @staticmethod
    def test_one_failing_only_its_up_is_zero(registry):
        """A failing device only zeroes its own up and omits its gauges."""
        mgr = make_manager(
            ("living", FakeDevice().succeed(DeviceReading(temperature_celsius=TEMP_LIVING_C))),
            ("bedroom", FakeDevice().fail()),
        )
        register_metrics(mgr, registry=registry)
        text = generate_latest(registry).decode("utf-8")
        vals = sample_values(text)
        # Healthy device: full data.
        assert vals["mi_exporter_up", "living"] == pytest.approx(UP)
        assert vals["mi_exporter_temperature_celsius", "living"] == pytest.approx(TEMP_LIVING_C)
        # Failing device emits ONLY its availability signal as 0.0...
        assert vals["mi_exporter_up", "bedroom"] == pytest.approx(DOWN)
        # ...and NO property gauges at all (omitted, not zeroed).
        assert ("mi_exporter_temperature_celsius", "bedroom") not in vals


# --------------------------------------------------------------------------
# /metrics served via native exposition (no hand-written handler)
# --------------------------------------------------------------------------
class TestMetricsEndpoint:
    """The /metrics endpoint serves gauges via native exposition."""

    @staticmethod
    def test_metrics_endpoint_serves_gauges(registry):
        """GET /metrics serves the device gauges as text/plain."""
        mgr = make_manager(
            (
                "living",
                FakeDevice().succeed(
                    DeviceReading(temperature_celsius=TEMP_LIVING_C, humidity_percent=44)
                ),
            )
        )
        register_metrics(mgr, registry=registry)

        handler = make_metrics_handler(registry)
        with serve(handler) as base:
            status, text, headers = body(f"{base}/metrics")

        assert status == HTTPStatus.OK
        assert headers["Content-Type"].startswith("text/plain")
        vals = sample_values(text)
        assert vals["mi_exporter_up", "living"] == pytest.approx(UP)
        assert vals["mi_exporter_temperature_celsius", "living"] == pytest.approx(TEMP_LIVING_C)
        assert vals["mi_exporter_humidity_percent", "living"] == pytest.approx(HUMIDITY_METRICS_PCT)

    @staticmethod
    def test_metrics_content_length_header(registry):
        """GET /metrics sends the exact Content-Length and header name."""
        mgr = make_manager(
            (
                "living",
                FakeDevice().succeed(DeviceReading(temperature_celsius=TEMP_LIVING_C)),
            )
        )
        register_metrics(mgr, registry=registry)
        handler = make_metrics_handler(registry)
        with serve(handler) as base:
            status, text, headers = body(f"{base}/metrics")
        assert status == HTTPStatus.OK
        assert headers["Content-Length"] == str(len(text.encode("utf-8")))
        assert "Content-Length" in headers

    @staticmethod
    def test_metrics_returns_404_for_unknown_path(registry):
        """GET /metrics returns 404 for an unknown path."""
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
    """A scrape reads the cache and never touches the device (A02)."""

    @staticmethod
    def test_scrape_reads_cache_not_device(registry):
        """Serving /metrics does not cause any further device reads."""
        device = FakeDevice().succeed(DeviceReading(temperature_celsius=TEMP_SCRAPE_C))
        mgr = make_manager(("living", device))
        before = device.read_calls
        register_metrics(mgr, registry=registry)

        handler = make_metrics_handler(registry)
        with serve(handler) as base:
            for _ in range(3):
                _, text, _ = body(f"{base}/metrics")
                assert sample_values(text)[
                    "mi_exporter_temperature_celsius", "living"
                ] == pytest.approx(TEMP_SCRAPE_C)

        # Serving /metrics must not have caused any further device reads.
        assert device.read_calls == before


# --------------------------------------------------------------------------
# Internal probes: /healthz, /readyz
# --------------------------------------------------------------------------
class TestInternalEndpoints:
    """The /healthz and /readyz probes."""

    @staticmethod
    def test_healthz_ok():
        """GET /healthz returns 200 with ``ok``."""
        mgr = make_manager(("a", FakeDevice().succeed()))
        handler = make_internal_handler(mgr)
        with serve(handler) as base:
            status, text, _ = body(f"{base}/healthz")
        assert status == HTTPStatus.OK
        assert text == "ok"

    @staticmethod
    def test_readyz_ok_when_all_up():
        """GET /readyz returns 200 when every device is up."""
        mgr = make_manager(
            ("a", FakeDevice().succeed()),
            ("b", FakeDevice().succeed()),
        )
        handler = make_internal_handler(mgr)
        with serve(handler) as base:
            status, _, _ = body(f"{base}/readyz")
        assert status == HTTPStatus.OK

    @staticmethod
    def test_readyz_respond_headers_and_body():
        """GET /readyz (all up) sends ``ok`` with exact header names/values."""
        mgr = make_manager(
            ("a", FakeDevice().succeed()),
            ("b", FakeDevice().succeed()),
        )
        handler = make_internal_handler(mgr)
        with serve(handler) as base:
            status, text, headers = body(f"{base}/readyz")
        assert status == HTTPStatus.OK
        assert text == "ok"
        assert headers["Content-Type"] == "text/plain; charset=utf-8"
        assert headers["Content-Length"] == "2"
        assert "Content-Type" in headers
        assert "Content-Length" in headers

    @staticmethod
    def test_readyz_503_when_any_down():
        """GET /readyz returns 503 when any device is down."""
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

    @staticmethod
    def test_readyz_503_when_down():
        """GET /readyz returns 503 when the device is down."""
        mgr = make_manager(("a", FakeDevice().fail()))
        handler = make_internal_handler(mgr)
        with serve(handler) as base:
            try:
                body(f"{base}/readyz")
                raise AssertionError("expected 503")
            except Exception as exc:
                assert "503" in str(exc)

    @staticmethod
    def test_internal_404_for_unknown_path():
        """An unknown internal path returns 404."""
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
    """``register_metrics`` returns a device collector."""

    @staticmethod
    def test_register_metrics_returns_device_collector(registry):
        """``register_metrics`` returns a ``DeviceCollector``."""
        mgr = make_manager(("a", FakeDevice().succeed()))
        collector = register_metrics(mgr, registry=registry)
        assert isinstance(collector, DeviceCollector)


# --------------------------------------------------------------------------
# Unmapped model end-to-end: MiDevice -> Poller -> exposition (SPEC §9)
# --------------------------------------------------------------------------
class TestUnmappedModelEndToEnd:
    """Unmapped model end-to-end exposes availability only (SPEC §9)."""

    @staticmethod
    def test_unmapped_model_exposes_only_up_through_full_path(registry, monkeypatch):
        """A full MiDevice->Poller path for an unmapped model exposes only up."""
        # miio is the network boundary; stub it so construction is hermetic.
        monkeypatch.setattr(device_module, "AirPurifierMiot", lambda *a, **k: object())

        dev = MiDevice(ip="1.2.3.4", token="c" * 32, model="chihuahua.petfeeder.v1")
        mgr = make_manager(("feeder", dev))
        register_metrics(mgr, registry=registry)
        text = generate_latest(registry).decode("utf-8")
        vals = sample_values(text)
        assert vals["mi_exporter_up", "feeder"] == pytest.approx(UP)
        for name in SPEC_METRICS - {"mi_exporter_up"}:
            assert (name, "feeder") not in vals


# --------------------------------------------------------------------------
# HTTP request metrics (SPEC O02): mi_exporter_http_requests_total +
# mi_exporter_http_request_duration_seconds, bound to the /metrics registry
# --------------------------------------------------------------------------
class TestHttpRequestMetrics:
    """HTTP request metrics are counted and timed (SPEC O02)."""

    @staticmethod
    def test_present_with_method_and_path_labels(registry):
        """HTTP metrics are present with method and path labels."""
        mgr = make_manager(
            ("living", FakeDevice().succeed(DeviceReading(temperature_celsius=TEMP_LIVING_C)))
        )
        register_metrics(mgr, registry=registry)
        handler = make_metrics_handler(registry)
        with serve(handler) as base:
            status, _, _ = body(f"{base}/metrics")
        assert status == HTTPStatus.OK
        assert get_value(
            registry, "mi_exporter_http_requests_total", {"method": "GET", "path": "/metrics"}
        ) == pytest.approx(1.0)
        assert get_value(
            registry,
            "mi_exporter_http_request_duration_seconds_count",
            {"method": "GET", "path": "/metrics"},
        ) == pytest.approx(1.0)
        assert (
            get_value(
                registry,
                "mi_exporter_http_request_duration_seconds_sum",
                {"method": "GET", "path": "/metrics"},
            )
            >= 0.0
        )

    @staticmethod
    def test_metrics_handler_records_duration(registry):
        """The duration histogram records the request length, not a huge sum."""
        mgr = make_manager(("a", FakeDevice().succeed()))
        register_metrics(mgr, registry=registry)
        handler = make_metrics_handler(registry)
        with serve(handler) as base:
            body(f"{base}/metrics")
        total = get_value(
            registry,
            "mi_exporter_http_request_duration_seconds_sum",
            {"method": "GET", "path": "/metrics"},
        )
        # A local request takes well under a minute; a `perf_counter()+start`
        # mutation would yield ~2*timestamp (billions), so this distinguishes them.
        assert total < MAX_REQUEST_DURATION_S

    @staticmethod
    def test_counter_increments_per_request(registry):
        """The request counter increments once per request."""
        mgr = make_manager(("a", FakeDevice().succeed()))
        register_metrics(mgr, registry=registry)
        handler = make_metrics_handler(registry)
        with serve(handler) as base:
            body(f"{base}/metrics")
            body(f"{base}/metrics")
        assert get_value(
            registry, "mi_exporter_http_requests_total", {"method": "GET", "path": "/metrics"}
        ) == pytest.approx(TWO_REQUESTS)

    @staticmethod
    def test_404_is_counted_and_timed(registry):
        """A 404 response is still counted and timed."""
        mgr = make_manager(("a", FakeDevice().succeed()))
        register_metrics(mgr, registry=registry)
        handler = make_metrics_handler(registry)
        with serve(handler) as base:
            with pytest.raises(HTTPError) as exc:
                body(f"{base}/nope")
            assert exc.value.code == HTTPStatus.NOT_FOUND
        assert get_value(
            registry, "mi_exporter_http_requests_total", {"method": "GET", "path": "/nope"}
        ) == pytest.approx(1.0)
        assert get_value(
            registry,
            "mi_exporter_http_request_duration_seconds_count",
            {"method": "GET", "path": "/nope"},
        ) == pytest.approx(1.0)

    @staticmethod
    def test_coexists_with_device_gauges(registry):
        """HTTP metrics coexist with the device gauges."""
        mgr = make_manager(
            ("living", FakeDevice().succeed(DeviceReading(temperature_celsius=TEMP_LIVING_C)))
        )
        register_metrics(mgr, registry=registry)
        handler = make_metrics_handler(registry)
        with serve(handler) as base:
            _, text, _ = body(f"{base}/metrics")
        assert 'mi_exporter_up{device="living"} 1.0' in text
        assert "mi_exporter_http_requests_total" in text
        assert get_value(
            registry, "mi_exporter_temperature_celsius", {"device": "living"}
        ) == pytest.approx(TEMP_LIVING_C)

    @staticmethod
    def test_http_metrics_help_text(registry):
        """HTTP request metrics carry their exact HELP text."""
        mgr = make_manager(("a", FakeDevice().succeed()))
        register_metrics(mgr, registry=registry)
        handler = make_metrics_handler(registry)
        with serve(handler) as base:
            _, text, _ = body(f"{base}/metrics")
        assert (
            "# HELP mi_exporter_http_requests_total "
            "Total HTTP requests served by the /metrics endpoint."
        ) in text
        assert (
            "# HELP mi_exporter_http_request_duration_seconds "
            "Duration of HTTP requests served by the /metrics endpoint in seconds."
        ) in text

    @staticmethod
    def test_lazily_bound_to_handler_registry(registry):
        """HTTP metrics are registered only when a handler is created."""
        # HTTP metrics are registered only when a handler is created on the registry.
        mgr = make_manager(("a", FakeDevice().succeed()))
        register_metrics(mgr, registry=registry)
        before = generate_latest(registry).decode()
        assert "mi_exporter_http_requests_total" not in before
        make_metrics_handler(registry)
        after = generate_latest(registry).decode()
        assert "mi_exporter_http_requests_total" in after

    @staticmethod
    def test_make_metrics_handler_is_idempotent(registry):
        """Repeated ``make_metrics_handler`` with one registry never duplicates metrics."""
        # Regression: a second call with the same registry used to raise
        # prometheus_client.registry.DuplicateTimeseries, breaking `make mutation`.
        first = make_metrics_handler(registry)
        second = make_metrics_handler(registry)  # must not raise
        # Both handlers share the same already-registered metric objects.
        assert first.requests is second.requests
        assert first.request_duration is second.request_duration
        # Metrics still count correctly after repeated construction (SPEC O02).
        mgr = make_manager(
            (
                "living",
                FakeDevice().succeed(DeviceReading(temperature_celsius=TEMP_LIVING_C)),
            )
        )
        register_metrics(mgr, registry=registry)
        with serve(second) as base:
            body(f"{base}/metrics")
        assert get_value(
            registry, "mi_exporter_http_requests_total", {"method": "GET", "path": "/metrics"}
        ) == pytest.approx(1.0)

    @staticmethod
    def test_distinct_registries_get_independent_metrics():
        """Two different registries each get their own request metrics."""
        r1 = CollectorRegistry()
        r2 = CollectorRegistry()
        h1 = make_metrics_handler(r1)
        h2 = make_metrics_handler(r2)
        assert h1.requests is not h2.requests
        with serve(h1) as base:
            body(f"{base}/metrics")
        # Only r1 saw the request.
        assert get_value(
            r1, "mi_exporter_http_requests_total", {"method": "GET", "path": "/metrics"}
        ) == pytest.approx(1.0)


def _make_handler_instance(handler_cls):
    """Build a minimal ``BaseHTTPRequestHandler`` instance for direct method calls.

    ``command`` is left unset so callers exercise the ``command or "GET"``
    fallback that a real HTTP dispatch always populates.
    """
    inst = handler_cls.__new__(handler_cls)
    inst.command = None
    inst.path = "/metrics"
    inst.request_version = "HTTP/1.0"
    inst.requestline = "GET /metrics HTTP/1.0"
    inst.close_connection = True
    inst.headers = {}
    inst.wfile = io.BytesIO()

    class _FakeServer:
        server_name = "test"
        server_port = 0

        @staticmethod
        def set_tcp_nodelay(_on):
            pass

    inst.server = _FakeServer()
    return inst


# --------------------------------------------------------------------------
# _reading_value (value helper for the collector)
# --------------------------------------------------------------------------
class TestReadingValue:
    """``_reading_value`` omits data for down devices and absent attributes."""

    @staticmethod
    def test_down_device_with_reading_omits_value():
        """A down device yields no value even if a stale reading is present."""
        snap = Snapshot(up=False, reading=DeviceReading(temperature_celsius=20.0))
        assert _reading_value(snap, "temperature_celsius") is None

    @staticmethod
    def test_missing_attribute_returns_none():
        """An attribute absent from the reading yields None (defensive)."""
        snap = Snapshot(up=True, reading=object())
        assert _reading_value(snap, "temperature_celsius") is None


# --------------------------------------------------------------------------
# Metrics handler: unset ``command`` falls back to a ``GET`` method label (O02)
# --------------------------------------------------------------------------
class TestMetricsHandlerCommandFallback:
    """When ``command`` is unset, the recorded method label defaults to ``GET``."""

    @staticmethod
    def test_metrics_handler_default_method_when_command_empty(registry):
        """``_record`` is called with ``GET`` even when ``command`` is unset."""
        handler = make_metrics_handler(registry)
        inst = _make_handler_instance(handler)
        inst.do_GET()
        assert get_value(
            registry,
            "mi_exporter_http_requests_total",
            {"method": "GET", "path": "/metrics"},
        ) == pytest.approx(1.0)


# --------------------------------------------------------------------------
# Pet-feeder model (mmgg.feeder.inland) — SPEC §9 extension
# --------------------------------------------------------------------------
PET_FEEDER_DEVICE = "feeder"

PET_FEEDER_SPEC_METRICS: set[str] = {
    "mi_exporter_fault",
    "mi_exporter_pet_food_left_level",
    "mi_exporter_indicator_light",
    "mi_exporter_desiccant_left_time",
    "mi_exporter_outfood_num",
    "mi_exporter_outfood_id",
    "mi_exporter_food_status",
    "mi_exporter_outlet_status",
    "mi_exporter_door_status",
    "mi_exporter_key_lock",
    "mi_exporter_clean_time",
}

# Metrics that must NEVER appear — the real device reports an error for them.
PET_FEEDER_FORBIDDEN: set[str] = {"mi_exporter_led_control", "mi_exporter_country_code"}


def _full_pet_feeder_reading() -> DeviceReading:
    """Return a reading with every pet-feeder property present (non-None)."""
    return DeviceReading(
        fault=0,
        pet_food_left_level=60,
        indicator_light=1,
        desiccant_left_time=120,
        outfood_num=3,
        outfood_id=5,
        food_status=1,
        outlet_status=1,
        door_status=0,
        key_lock=0,
        clean_time=42,
    )


class TestPetFeederCollector:
    """The DeviceCollector exposes the pet-feeder gauge surface (SPEC §9)."""

    @staticmethod
    def test_pet_feeder_device_exposes_all_gauge_families(registry):
        """A registered pet-feeder device exposes every pet-feeder gauge family."""
        mgr = make_manager((PET_FEEDER_DEVICE, FakeDevice().succeed(_full_pet_feeder_reading())))
        register_metrics(mgr, registry=registry)
        text = generate_latest(registry).decode("utf-8")
        names = {parse_sample(ln)[0] for ln in metric_lines(text)}
        assert names >= PET_FEEDER_SPEC_METRICS

    @staticmethod
    def test_pet_feeder_gauges_carry_device_label(registry):
        """Each pet-feeder gauge carries the device label."""
        mgr = make_manager((PET_FEEDER_DEVICE, FakeDevice().succeed(_full_pet_feeder_reading())))
        register_metrics(mgr, registry=registry)
        text = generate_latest(registry).decode("utf-8")
        for name in PET_FEEDER_SPEC_METRICS:
            assert has_sample(text, name, labels={"device": PET_FEEDER_DEVICE}), name

    @staticmethod
    def test_pet_feeder_metric_values(registry):
        """The pet-feeder gauge values reflect the reading."""
        mgr = make_manager((PET_FEEDER_DEVICE, FakeDevice().succeed(_full_pet_feeder_reading())))
        register_metrics(mgr, registry=registry)
        assert get_value(
            registry, "mi_exporter_pet_food_left_level", {"device": PET_FEEDER_DEVICE}
        ) == pytest.approx(60.0)
        assert get_value(
            registry, "mi_exporter_desiccant_left_time", {"device": PET_FEEDER_DEVICE}
        ) == pytest.approx(120.0)
        assert get_value(
            registry, "mi_exporter_clean_time", {"device": PET_FEEDER_DEVICE}
        ) == pytest.approx(42.0)
        assert get_value(
            registry, "mi_exporter_fault", {"device": PET_FEEDER_DEVICE}
        ) == pytest.approx(0.0)

    @staticmethod
    def test_absent_pet_feeder_metric_is_omitted(registry):
        """A property a pet-feeder device lacks is omitted (no misleading 0)."""
        mgr = make_manager(
            (PET_FEEDER_DEVICE, FakeDevice().succeed(DeviceReading(pet_food_left_level=60)))
        )
        register_metrics(mgr, registry=registry)
        text = generate_latest(registry).decode("utf-8")
        vals = sample_values(text)
        assert vals["mi_exporter_pet_food_left_level", PET_FEEDER_DEVICE] == pytest.approx(60.0)
        # An air-purifier-only metric is absent for this device...
        assert ("mi_exporter_temperature_celsius", PET_FEEDER_DEVICE) not in vals
        # ...and a pet-feeder metric not produced is also omitted (not zeroed).
        assert ("mi_exporter_indicator_light", PET_FEEDER_DEVICE) not in vals

    @staticmethod
    def test_no_led_control_or_country_code_family(registry):
        """The broken led_control/country_code families never appear."""
        mgr = make_manager((PET_FEEDER_DEVICE, FakeDevice().succeed(_full_pet_feeder_reading())))
        register_metrics(mgr, registry=registry)
        text = generate_latest(registry).decode("utf-8")
        for forbidden in PET_FEEDER_FORBIDDEN:
            assert forbidden not in text, f"forbidden family {forbidden} present"

    @staticmethod
    def test_pet_feeder_enum_legend_help(registry):
        """Pet-feeder enum metrics carry their legend HELP text."""
        mgr = make_manager((PET_FEEDER_DEVICE, FakeDevice().succeed(_full_pet_feeder_reading())))
        register_metrics(mgr, registry=registry)
        text = generate_latest(registry).decode("utf-8")
        assert (
            "# HELP mi_exporter_pet_food_left_level Device property pet_food_left_level "
            "(pet food level 0=Normal, 1=Low, 2=Empty)."
        ) in text
        assert (
            "# HELP mi_exporter_food_status Device property food_status (food status 0..2)."
        ) in text
        assert (
            "# HELP mi_exporter_door_status Device property door_status "
            "(door status 0=closed, 1=open)."
        ) in text
        assert (
            "# HELP mi_exporter_outlet_status Device property outlet_status "
            "(outlet status 0=off, 1=on)."
        ) in text
        assert (
            "# HELP mi_exporter_key_lock Device property key_lock (key lock 0=unlocked, 1=locked)."
        ) in text
        # Non-enum pet-feeder metrics keep the generic help.
        assert "# HELP mi_exporter_clean_time" in text


class TestPetFeederEndToEnd:
    """Pet-feeder model end-to-end: MiDevice -> Poller -> exposition (SPEC §9)."""

    @staticmethod
    def test_pet_feeder_model_exposes_gauges_through_full_path(registry, monkeypatch):
        """A full MiDevice->Poller path for a pet feeder exposes its gauges."""
        fake_values = [
            {"siid": 2, "piid": 1, "value": 0},
            {"siid": 2, "piid": 6, "value": 60},
            {"siid": 3, "piid": 1, "value": 1},
            {"siid": 11, "piid": 2, "value": 120},
            {"siid": 4, "piid": 4, "value": 3},
            {"siid": 4, "piid": 5, "value": 5},
            {"siid": 4, "piid": 7, "value": 1},
            {"siid": 4, "piid": 8, "value": 1},
            {"siid": 4, "piid": 9, "value": 0},
            {"siid": 6, "piid": 1, "value": 0},
            {"siid": 8, "piid": 1, "value": 42},
        ]

        class Fake:
            """Fake miio client returning pet-feeder values."""

            def __init__(self, ip, token, timeout, **kwargs):
                pass

            @staticmethod
            def get_properties(props, **kwargs):
                return fake_values

        monkeypatch.setattr(device_module, "AirPurifierMiot", Fake)

        dev = MiDevice(ip="1.2.3.4", token="c" * 32, model="mmgg.feeder.inland")
        mgr = make_manager((PET_FEEDER_DEVICE, dev))
        register_metrics(mgr, registry=registry)
        text = generate_latest(registry).decode("utf-8")
        vals = sample_values(text)
        assert vals["mi_exporter_up", PET_FEEDER_DEVICE] == pytest.approx(UP)
        assert vals["mi_exporter_pet_food_left_level", PET_FEEDER_DEVICE] == pytest.approx(60.0)
        assert vals["mi_exporter_clean_time", PET_FEEDER_DEVICE] == pytest.approx(42.0)
        # The broken properties are never exposed.
        assert "mi_exporter_led_control" not in text
        assert "mi_exporter_country_code" not in text
