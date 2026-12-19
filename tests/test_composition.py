"""Supplementary hermetic tests for the composition root (SPEC §5, O01, A02).

These cover the wiring and lifecycle code that the module-level unit tests do
not reach: ``main()``, ``create_*_server``, ``_parse_addr``, ``_setup_logging``,
``_serve``, the background poller loop, and the defensive ``MiDevice.read``
branches. Everything is hermetic — no network, no real device (T03).
"""

from __future__ import annotations

import logging
import threading
import time
from http.server import HTTPStatus
from urllib.request import urlopen

import pytest
from prometheus_client import CollectorRegistry

from mi_exporter import config as config_module
from mi_exporter import device as device_module
from mi_exporter import server as server_module
from mi_exporter.config import Config, DeviceSpec
from mi_exporter.device import DeviceError, DeviceReading, MiDevice
from mi_exporter.poller import Poller, PollerManager
from mi_exporter.server import (
    _parse_addr,  # ruff: ignore[import-private-name] - test of internal addr parsing
    _serve,  # ruff: ignore[import-private-name] - test of internal serve wiring
    _setup_logging,  # ruff: ignore[import-private-name] - test of internal logging setup
    create_internal_server,
    create_metrics_server,
    main,
)

DEFENSIVE_TEMP_C = 22.5


class FakeDevice:
    """Records every read; can be configured to succeed or fail."""

    def __init__(self) -> None:
        """Reset the read state."""
        self.read_calls = 0
        self._reading = DeviceReading(temperature_celsius=21.0)
        self._error: DeviceError | None = None

    def succeed(self) -> FakeDevice:
        """Clear any error."""
        self._error = None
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


# --------------------------------------------------------------------------
# _parse_addr
# --------------------------------------------------------------------------
class TestParseAddr:
    """``_parse_addr`` maps an address string to host/port."""

    @pytest.mark.parametrize(
        ("addr", "expected"),
        [
            (":8080", ("0.0.0.0", 8080)),
            ("127.0.0.1:8081", ("127.0.0.1", 8081)),
            ("0.0.0.0:9000", ("0.0.0.0", 9000)),
        ],
    )
    @staticmethod
    def test_parse_addr(addr, expected):
        """``_parse_addr`` parses the address string."""
        assert _parse_addr(addr) == expected


# --------------------------------------------------------------------------
# _setup_logging (L04: text and json)
# --------------------------------------------------------------------------
class TestSetupLogging:
    """``_setup_logging`` configures text and JSON logging (L04)."""

    @staticmethod
    def test_setup_logging_text():
        """Text logging sets the root level and adds a handler."""
        _setup_logging("debug", "text")
        root = logging.getLogger()
        assert root.level == logging.DEBUG
        assert root.handlers

    @staticmethod
    def test_setup_logging_json():
        """JSON logging uses a ``JsonFormatter``."""
        _setup_logging("info", "json")
        root = logging.getLogger()
        assert root.level == logging.INFO
        assert any(type(h.formatter).__name__ == "JsonFormatter" for h in root.handlers)
        root.info("hello json")
        _setup_logging("info", "text")  # reset for other tests


# --------------------------------------------------------------------------
# create_*_server
# --------------------------------------------------------------------------
class TestCreateServers:
    """``create_metrics_server`` / ``create_internal_server`` serve requests."""

    def test_create_metrics_server_serves(self):
        """The metrics server serves ``/metrics``."""
        device = FakeDevice().succeed()
        poller = Poller(device, interval_s=1.0)
        poller.poll_once()
        mgr = PollerManager([poller])
        registry = CollectorRegistry()
        server_module.register_metrics(mgr, registry=registry)
        srv = create_metrics_server("127.0.0.1:0", registry=registry)
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        try:
            host, port = srv.server_address
            status, body = self._get(f"http://{host}:{port}/metrics")
            assert status == HTTPStatus.OK
            assert b'mi_exporter_up{device=""} 1.0' in body
        finally:
            srv.shutdown()
            srv.server_close()
            thread.join(timeout=2)

    def test_create_internal_server_serves(self):
        """The internal server serves ``/healthz``."""
        device = FakeDevice().succeed()
        poller = Poller(device, interval_s=1.0)
        poller.poll_once()
        mgr = PollerManager([poller])
        srv = create_internal_server("127.0.0.1:0", mgr)
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        try:
            host, port = srv.server_address
            status, body = self._get(f"http://{host}:{port}/healthz")
            assert status == HTTPStatus.OK
            assert body == b"ok"
        finally:
            srv.shutdown()
            srv.server_close()
            thread.join(timeout=2)

    @staticmethod
    def _get(url: str) -> tuple[int, bytes]:
        """GET ``url`` and return (status, body)."""
        with urlopen(url) as resp:
            return resp.status, resp.read()


# --------------------------------------------------------------------------
# _serve
# --------------------------------------------------------------------------
class TestServe:
    """``_serve`` runs both servers until shutdown."""

    @staticmethod
    def test_serve_runs_both_servers():
        """``_serve`` serves both servers and returns after shutdown."""
        device = FakeDevice().succeed()
        poller = Poller(device, interval_s=1.0)
        mgr = PollerManager([poller])
        metrics = create_metrics_server("127.0.0.1:0")
        internal = create_internal_server("127.0.0.1:0", mgr)
        thread = threading.Thread(target=_serve, args=(metrics, internal), daemon=True)
        thread.start()
        try:
            time.sleep(0.1)
            metrics.shutdown()  # unblock the blocking serve_forever
        finally:
            thread.join(timeout=5)
            metrics.server_close()
            internal.server_close()
        assert not thread.is_alive()


# --------------------------------------------------------------------------
# main() composition root
# --------------------------------------------------------------------------
class TestMain:
    """``main`` wires the components together."""

    @staticmethod
    def test_main_wires_components(monkeypatch):
        """``main`` registers, creates, and serves the components."""
        calls: list[str] = []

        class FakeServer:
            """A minimal stand-in for the HTTPServer type."""

            @staticmethod
            def server_close() -> None:
                calls.append("server_close")

        cfg = Config(
            listen_addr="127.0.0.1:0",
            internal_addr="127.0.0.1:0",
            devices=(DeviceSpec(ip="10.0.0.5", token="a" * 32, name="living"),),
        )

        monkeypatch.setattr(server_module, "load_config", lambda: cfg)
        monkeypatch.setattr(
            server_module, "MiDevice", lambda ip, token, model, timeout_s: FakeDevice()
        )
        monkeypatch.setattr(
            server_module,
            "register_metrics",
            lambda manager, registry=None: calls.append("register"),
        )
        monkeypatch.setattr(
            server_module,
            "create_metrics_server",
            lambda addr, registry=None: (calls.append("metrics"), FakeServer())[1],
        )
        monkeypatch.setattr(
            server_module,
            "create_internal_server",
            lambda addr, manager: (calls.append("internal"), FakeServer())[1],
        )
        monkeypatch.setattr(server_module, "_serve", lambda m, i: calls.append("serve"))

        main()
        assert "register" in calls
        assert "metrics" in calls
        assert "internal" in calls
        assert "serve" in calls
        assert "server_close" in calls


# --------------------------------------------------------------------------
# Poller background loop (start/stop)
# --------------------------------------------------------------------------
class TestPollerLifecycle:
    """The poller background loop starts and stops cleanly."""

    @staticmethod
    def test_start_stop_runs_background_loop():
        """Starting runs the loop and stopping halts it."""
        device = FakeDevice().succeed()
        poller = Poller(device, interval_s=0.01)
        poller.start()
        time.sleep(0.1)
        assert device.read_calls >= 1
        assert poller.snapshot().up is True
        poller.stop()
        calls_after = device.read_calls
        time.sleep(0.03)
        assert device.read_calls == calls_after  # stopped

    @staticmethod
    def test_start_is_idempotent():
        """Starting an already-started poller is a no-op."""
        device = FakeDevice().succeed()
        poller = Poller(device, interval_s=0.01)
        poller.start()
        poller.start()  # second start is a no-op
        time.sleep(0.05)
        assert poller.snapshot().up is True
        poller.stop()


# --------------------------------------------------------------------------
# Defensive MiDevice.read branches (S17/S25)
# --------------------------------------------------------------------------
def _make_device(monkeypatch, values):
    """Patch ``device_module.AirPurifierMiot`` and return (device, holder)."""
    holder: dict = {}

    class Fake:
        """Fake client returning the configured values."""

        def __init__(self, ip, token, timeout, **kwargs):
            self._values = values

        def get_properties(self, props, **kwargs):
            return self._values

    def factory(ip, token, timeout=5.0, **kwargs):
        inst = Fake(ip, token, timeout, **kwargs)
        holder["instance"] = inst
        return inst

    monkeypatch.setattr(device_module, "AirPurifierMiot", factory)
    return MiDevice(ip="1.2.3.4", token="c" * 32), holder


class TestMiDeviceDefensive:
    """Defensive ``MiDevice.read`` branches (S17/S25)."""

    @staticmethod
    def test_non_list_response_is_tolerated(monkeypatch):
        """A non-list response is tolerated."""
        dev, _ = _make_device(monkeypatch, {"not": "a list"})
        reading = dev.read()
        assert reading.temperature_celsius is None
        assert reading.use_time_hours is None

    @staticmethod
    def test_non_dict_items_and_null_values_tolerated(monkeypatch):
        """Non-dict items and null values are tolerated."""
        dev, _ = _make_device(
            monkeypatch,
            ["garbage", {"siid": 3, "piid": 8, "value": DEFENSIVE_TEMP_C}, None],
        )
        reading = dev.read()
        assert reading.temperature_celsius == pytest.approx(DEFENSIVE_TEMP_C)

    @staticmethod
    def test_bool_and_huge_values_coerced_to_none(monkeypatch):
        """Bool and huge values are coerced to None."""
        dev, _ = _make_device(
            monkeypatch,
            [
                {"siid": 3, "piid": 8, "value": True},  # bool -> None
                {"siid": 3, "piid": 7, "value": 10**400},  # huge float -> None
            ],
        )
        reading = dev.read()
        assert reading.temperature_celsius is None
        assert reading.humidity_percent is None


# --------------------------------------------------------------------------
# config: token_masked for an empty token, and load from os.environ
# --------------------------------------------------------------------------
class TestConfigExtra:
    """Extra config: empty-token masking and os.environ defaults."""

    @staticmethod
    def test_token_masked_empty():
        """An empty token yields an empty masked token."""
        assert not DeviceSpec(ip="1.1.1.1", token="").token_masked

    @staticmethod
    def test_load_config_uses_environ_defaults(monkeypatch):
        """``load_config`` reads defaults from ``os.environ``."""
        monkeypatch.setenv("XIAOMI_IP", "10.1.2.3")
        monkeypatch.setenv("XIAOMI_TOKEN", "f" * 32)
        cfg = config_module.load_config()
        assert cfg.listen_addr == ":8080"
        assert cfg.internal_addr == ":8081"
        assert cfg.devices[0].ip == "10.1.2.3"
