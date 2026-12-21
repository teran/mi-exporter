"""Composition root + HTTP servers (SPEC §4/§5/§9, A02, O01).

The device gauges are exposed through a custom :class:`DeviceCollector`
registered in a ``prometheus-client`` registry. ``/metrics`` is served by
``prometheus-client``'s **native** ``generate_latest`` exposition (no
hand-written handler); ``/healthz`` and ``/readyz`` live on the internal
listener. Scraping reads only the poller's in-memory cache and never touches
the device (A02).
"""

from __future__ import annotations

import json
import logging
import threading
import time
from collections.abc import Iterable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from prometheus_client import Counter, Histogram, generate_latest
from prometheus_client.core import GaugeMetricFamily
from prometheus_client.registry import REGISTRY, Collector, CollectorRegistry

from mi_exporter.config import Config, load_config
from mi_exporter.device import MiDevice, all_metric_names
from mi_exporter.poller import Poller, PollerManager, Snapshot

__all__ = [
    "DeviceCollector",
    "create_internal_server",
    "create_metrics_server",
    "main",
    "make_internal_handler",
    "make_metrics_handler",
    "register_metrics",
]

_GAUGE_ATTRS: list[tuple[str, str]] = [(f"mi_exporter_{name}", name) for name in all_metric_names()]

# Value legend for the enum-like (non-continuous) device metrics (SPEC §9).
# Values stay numeric; only the HELP text documents what they mean.
_ENUM_LEGENDS: dict[str, str] = {
    "mi_exporter_aqi_state": "air-quality level 0..5",
    "mi_exporter_power": "power state 0=off, 1=on",
    "mi_exporter_mode": "mode 0=Auto, 1=Silent, 2=Favorite, 3=Fan",
    "mi_exporter_fault": "fault code, 0=none",
    # Pet-feeder family (mmgg.feeder.inland), SPEC §9 extension.
    "mi_exporter_pet_food_left_level": "pet food level 0=Normal, 1=Low, 2=Empty",
    "mi_exporter_food_status": "food status 0..2",
    "mi_exporter_door_status": "door status 0=closed, 1=open",
    "mi_exporter_outlet_status": "outlet status 0=off, 1=on",
    "mi_exporter_key_lock": "key lock 0=unlocked, 1=locked",
}


def _reading_value(snap: Snapshot, attr: str) -> float | None:
    """Return ``attr`` as a float, or ``None`` when there is no data to report.

    ``None`` (not ``0.0``) marks "no data" so the collector can omit the sample
    for that device instead of publishing a misleading zero (a down device or
    an absent property). ``mi_exporter_up`` is unaffected and still emits 0.0
    for a down device — that is data about availability.
    """
    if not snap.up or snap.reading is None:
        return None
    value = getattr(snap.reading, attr, None)
    if value is None:
        return None
    return float(value)


class DeviceCollector(Collector):
    """Exposes the SPEC §9 device gauge families from the poller manager.

    Every gauge family (including ``mi_exporter_up``) carries a ``device``
    label so multiple devices are exposed as distinct series. The registry
    consumes the ``collect`` generator lazily, so all families are fully
    populated with ``add_metric`` BEFORE any is yielded.
    """

    def __init__(self, manager: PollerManager) -> None:
        """Store the poller manager that backs this collector."""
        self._manager = manager

    def collect(self) -> Iterable[GaugeMetricFamily]:
        """Yield the SPEC §9 gauge families for every managed device."""
        up = GaugeMetricFamily(
            "mi_exporter_up",
            "Whether the last device poll succeeded (1) or failed (0).",
            labels=["device"],
        )
        gauges: dict[str, GaugeMetricFamily] = {
            name: GaugeMetricFamily(
                name,
                (
                    f"Device property {attr} ({_ENUM_LEGENDS[name]})."
                    if name in _ENUM_LEGENDS
                    else f"Device property {attr} (omitted when unavailable)."
                ),
                labels=["device"],
            )
            for name, attr in _GAUGE_ATTRS
        }
        for key, snap in self._manager.items():
            up.add_metric([key], 1.0 if snap.up else 0.0)
            for name, attr in _GAUGE_ATTRS:
                value = _reading_value(snap, attr)
                if value is not None:
                    gauges[name].add_metric([key], value)
        yield up
        yield from gauges.values()


def register_metrics(
    manager: PollerManager, registry: CollectorRegistry = REGISTRY
) -> DeviceCollector:
    """Register a :class:`DeviceCollector` on ``registry`` and return it."""
    collector = DeviceCollector(manager)
    registry.register(collector)
    return collector


def _parse_addr(addr: str) -> tuple[str, int]:
    """Split a ``host:port`` (or ``:port``) address into a socket pair."""
    host, _, port = addr.rpartition(":")
    return (host or "0.0.0.0", int(port))  # ruff: ignore[hardcoded-bind-all-interfaces] by design


class _HttpMetrics:
    """The SPEC O02 request metrics bound to one registry.

    A small holder so both the Counter and the Histogram can be returned and
    reused as a pair, keeping ``make_metrics_handler`` idempotent.
    """

    __slots__ = ("request_duration", "requests")

    def __init__(self, requests: Counter, request_duration: Histogram) -> None:
        """Store the bound request Counter and duration Histogram."""
        self.requests = requests
        self.request_duration = request_duration


# One metrics pair per registry. Reusing the pair makes ``make_metrics_handler``
# idempotent: a second call with the same registry returns the already-registered
# metrics instead of registering duplicates (SPEC O02, C02 mutation-test gate).
_HTTP_METRICS_CACHE: dict[CollectorRegistry, _HttpMetrics] = {}
_HTTP_METRICS_LOCK = threading.Lock()


def _get_http_metrics(registry: CollectorRegistry) -> _HttpMetrics:
    """Return the SPEC O02 request metrics for ``registry``, creating them once."""
    with _HTTP_METRICS_LOCK:
        metrics = _HTTP_METRICS_CACHE.get(registry)
        if metrics is None:
            requests_metric = Counter(
                "mi_exporter_http_requests_total",
                "Total HTTP requests served by the /metrics endpoint.",
                ("method", "path"),
                registry=registry,
            )
            request_duration_metric = Histogram(
                "mi_exporter_http_request_duration_seconds",
                "Duration of HTTP requests served by the /metrics endpoint in seconds.",
                ("method", "path"),
                registry=registry,
            )
            metrics = _HttpMetrics(requests_metric, request_duration_metric)
            _HTTP_METRICS_CACHE[registry] = metrics
        return metrics


def make_metrics_handler(registry: CollectorRegistry = REGISTRY) -> type[BaseHTTPRequestHandler]:
    """Return a handler serving ``/metrics`` via native ``generate_latest``.

    The returned handler is instrumented with a request counter and a request
    duration histogram (``mi_exporter_http_requests_total`` /
    ``mi_exporter_http_request_duration_seconds``, labelled ``method`` and
    ``path``), both bound to ``registry`` so they appear in the ``/metrics``
    output. Every served request — success and 404 alike — is counted and timed
    (SPEC O02).
    """
    metrics = _get_http_metrics(registry)
    requests_metric = metrics.requests
    request_duration_metric = metrics.request_duration

    class MetricsHandler(BaseHTTPRequestHandler):
        # Bound metrics, attached as class attributes so tests can inspect them.
        requests = requests_metric
        request_duration = request_duration_metric

        def do_GET(self) -> None:
            start = time.perf_counter()
            try:
                if self.path != "/metrics":
                    self.send_error(404)
                    return
                body = generate_latest(registry)
                self.send_response(200)
                self.send_header("Content-Type", "text/plain; version=0.0.4; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            finally:
                self._record(self.command or "GET", self.path, start)

        def _record(self, method: str, path: str, start: float) -> None:
            duration = time.perf_counter() - start
            self.requests.labels(method=method, path=path).inc()
            self.request_duration.labels(method=method, path=path).observe(duration)

        def log_message(self, _format: str, *args: Any) -> None:  # ruff: ignore[unused-self] override of base handler
            return

    return MetricsHandler


def make_internal_handler(manager: PollerManager) -> type[BaseHTTPRequestHandler]:
    """Return a handler serving ``/healthz`` and ``/readyz`` probes."""

    class InternalHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.path == "/healthz":
                self._respond(200, b"ok")
            elif self.path == "/readyz":
                if manager.all_up():
                    self._respond(200, b"ok")
                else:
                    self.send_error(503)
            else:
                self.send_error(404)

        def _respond(self, status: int, body: bytes) -> None:
            self.send_response(status)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, _format: str, *args: Any) -> None:  # ruff: ignore[unused-self] override of base handler
            return

    return InternalHandler


def create_metrics_server(
    listen_addr: str, registry: CollectorRegistry = REGISTRY
) -> ThreadingHTTPServer:
    """Create the product HTTP server for ``/metrics`` on ``listen_addr``."""
    host, port = _parse_addr(listen_addr)
    return ThreadingHTTPServer((host, port), make_metrics_handler(registry))


def create_internal_server(internal_addr: str, manager: PollerManager) -> ThreadingHTTPServer:
    """Create the internal HTTP server for the probes on ``internal_addr``."""
    host, port = _parse_addr(internal_addr)
    return ThreadingHTTPServer((host, port), make_internal_handler(manager))


def _setup_logging(log_level: str, log_format: str) -> None:
    level = getattr(logging, log_level.upper(), logging.INFO)
    if log_format == "json":

        class JsonFormatter(logging.Formatter):
            def format(self, record: logging.LogRecord) -> str:
                payload = {
                    "ts": self.formatTime(record),
                    "level": record.levelname,
                    "logger": record.name,
                    "message": record.getMessage(),
                }
                return json.dumps(payload)

        handler: logging.Handler = logging.StreamHandler()
        handler.setFormatter(JsonFormatter())
    else:
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s"))

    root = logging.getLogger()
    root.handlers.clear()
    root.addHandler(handler)
    root.setLevel(level)


def _serve(metrics_server: ThreadingHTTPServer, internal_server: ThreadingHTTPServer) -> None:
    """Serve the internal probes in a daemon thread and block on ``/metrics``."""
    internal_thread = threading.Thread(
        target=internal_server.serve_forever, daemon=True, name="internal-server"
    )
    internal_thread.start()
    try:
        metrics_server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        internal_server.shutdown()
        internal_server.server_close()


def main() -> None:
    """Composition root: wire config -> devices -> pollers -> HTTP servers."""
    cfg: Config = load_config()
    _setup_logging(cfg.log_level, cfg.log_format)
    logger = logging.getLogger("mi_exporter")
    logger.info(
        "starting mi-exporter with %d device(s): %s",
        len(cfg.devices),
        ", ".join(spec.label for spec in cfg.devices),
    )

    manager = PollerManager(
        Poller(
            device=MiDevice(spec.ip, spec.token, model=spec.model, timeout_s=5.0),
            interval_s=spec.poll_interval_s or cfg.poll_interval_s,
            key=spec.label,
        )
        for spec in cfg.devices
    )
    register_metrics(manager)

    metrics_server = create_metrics_server(cfg.listen_addr)
    internal_server = create_internal_server(cfg.internal_addr, manager)

    logger.info(
        "serving %d device(s) on %s, /healthz /readyz on %s",
        len(cfg.devices),
        cfg.listen_addr,
        cfg.internal_addr,
    )

    manager.start()
    try:
        _serve(metrics_server, internal_server)
    finally:
        manager.stop()
        metrics_server.server_close()
