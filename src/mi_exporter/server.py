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
from collections.abc import Iterable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from prometheus_client import generate_latest
from prometheus_client.core import GaugeMetricFamily
from prometheus_client.registry import REGISTRY, Collector, CollectorRegistry

from mi_exporter.config import Config, load_config
from mi_exporter.device import MiDevice
from mi_exporter.poller import Poller, Snapshot

__all__ = [
    "DeviceCollector",
    "create_internal_server",
    "create_metrics_server",
    "main",
    "make_internal_handler",
    "make_metrics_handler",
    "register_metrics",
]

_GAUGE_ATTRS: list[tuple[str, str]] = [
    ("mi_exporter_temperature_celsius", "temperature_celsius"),
    ("mi_exporter_humidity_percent", "humidity_percent"),
    ("mi_exporter_pm25_density_ugm3", "pm25_density_ugm3"),
    ("mi_exporter_filter_life_percent", "filter_life_percent"),
    ("mi_exporter_filter_used_hours", "filter_used_hours"),
    ("mi_exporter_motor_speed_rpm", "motor_speed_rpm"),
    ("mi_exporter_aqi_state", "aqi_state"),
    ("mi_exporter_power", "power"),
    ("mi_exporter_mode", "mode"),
    ("mi_exporter_fault", "fault"),
    ("mi_exporter_use_time_hours", "use_time_hours"),
]


def _gauge_value(snap: Snapshot, attr: str) -> float:
    if not snap.up or snap.reading is None:
        return 0.0
    value = getattr(snap.reading, attr, None)
    if value is None:
        return 0.0
    return float(value)


class DeviceCollector(Collector):
    """Exposes the SPEC §9 device gauge families from the poller's cache."""

    def __init__(self, poller: Poller) -> None:
        self._poller = poller

    def collect(self) -> Iterable[GaugeMetricFamily]:
        snap = self._poller.snapshot()
        yield GaugeMetricFamily(
            "mi_exporter_up",
            "Whether the last device poll succeeded (1) or failed (0).",
            value=1.0 if snap.up else 0.0,
        )
        for name, attr in _GAUGE_ATTRS:
            yield GaugeMetricFamily(
                name,
                f"Device property {attr} (0.0 when unavailable).",
                value=_gauge_value(snap, attr),
            )


def register_metrics(poller: Poller, registry: CollectorRegistry = REGISTRY) -> DeviceCollector:
    """Register a :class:`DeviceCollector` on ``registry`` and return it."""
    collector = DeviceCollector(poller)
    registry.register(collector)
    return collector


def _parse_addr(addr: str) -> tuple[str, int]:
    """Split a ``host:port`` (or ``:port``) address into a socket pair."""
    if addr.startswith(":"):
        return ("0.0.0.0", int(addr[1:]))  # noqa: S104 - bind all interfaces by design
    host, _, port = addr.rpartition(":")
    return (host or "0.0.0.0", int(port))  # noqa: S104 - bind all interfaces by design


def make_metrics_handler(registry: CollectorRegistry = REGISTRY) -> type[BaseHTTPRequestHandler]:
    """Return a handler serving ``/metrics`` via native ``generate_latest``."""

    class MetricsHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.path != "/metrics":
                self.send_error(404)
                return
            body = generate_latest(registry)
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; version=0.0.4; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

    return MetricsHandler


def make_internal_handler(poller: Poller) -> type[BaseHTTPRequestHandler]:
    """Return a handler serving ``/healthz`` and ``/readyz`` probes."""

    class InternalHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.path == "/healthz":
                self._respond(200, b"ok")
            elif self.path == "/readyz":
                if poller.snapshot().up:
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

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

    return InternalHandler


def create_metrics_server(
    listen_addr: str, registry: CollectorRegistry = REGISTRY
) -> ThreadingHTTPServer:
    """Create the product HTTP server for ``/metrics`` on ``listen_addr``."""
    host, port = _parse_addr(listen_addr)
    return ThreadingHTTPServer((host, port), make_metrics_handler(registry))


def create_internal_server(internal_addr: str, poller: Poller) -> ThreadingHTTPServer:
    """Create the internal HTTP server for the probes on ``internal_addr``."""
    host, port = _parse_addr(internal_addr)
    return ThreadingHTTPServer((host, port), make_internal_handler(poller))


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
    """Composition root: wire config -> device -> poller -> HTTP servers."""
    cfg: Config = load_config()
    _setup_logging(cfg.log_level, cfg.log_format)
    logger = logging.getLogger("mi_exporter")
    logger.info("starting mi-exporter (token=%s)", cfg.token_masked)

    device = MiDevice(cfg.xiaomi_ip, cfg.xiaomi_token, timeout_s=5.0)
    poller = Poller(device, interval_s=cfg.poll_interval_s)
    register_metrics(poller)

    metrics_server = create_metrics_server(cfg.listen_addr)
    internal_server = create_internal_server(cfg.internal_addr, poller)

    logger.info(
        "serving /metrics on %s, /healthz /readyz on %s",
        cfg.listen_addr,
        cfg.internal_addr,
    )

    poller.start()
    try:
        _serve(metrics_server, internal_server)
    finally:
        poller.stop()
        metrics_server.server_close()
