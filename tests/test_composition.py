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

import pytest
from prometheus_client import CollectorRegistry

from mi_exporter import config as config_module
from mi_exporter import server as server_module
from mi_exporter.config import Config, DeviceSpec
from mi_exporter.device import DeviceError, DeviceReading, MiDevice
from mi_exporter.poller import Poller, PollerManager
from mi_exporter.server import (
    _parse_addr,
    _serve,
    _setup_logging,
    create_internal_server,
    create_metrics_server,
    main,
)


class FakeDevice:
    def __init__(self) -> None:
        self.read_calls = 0
        self._reading = DeviceReading(temperature_celsius=21.0)
        self._error: DeviceError | None = None

    def succeed(self) -> FakeDevice:
        self._error = None
        return self

    def fail(self) -> FakeDevice:
        self._error = DeviceError("offline")
        return self

    def read(self) -> DeviceReading:
        self.read_calls += 1
        if self._error is not None:
            raise self._error
        return self._reading


# --------------------------------------------------------------------------
# _parse_addr
# --------------------------------------------------------------------------
class TestParseAddr:
    @pytest.mark.parametrize(
        ("addr", "expected"),
        [
            (":8080", ("0.0.0.0", 8080)),
            ("127.0.0.1:8081", ("127.0.0.1", 8081)),
            ("0.0.0.0:9000", ("0.0.0.0", 9000)),
        ],
    )
    def test_parse_addr(self, addr, expected):
        assert _parse_addr(addr) == expected


# --------------------------------------------------------------------------
# _setup_logging (L04: text and json)
# --------------------------------------------------------------------------
class TestSetupLogging:
    def test_setup_logging_text(self):
        _setup_logging("debug", "text")
        root = logging.getLogger()
        assert root.level == logging.DEBUG
        assert root.handlers

    def test_setup_logging_json(self):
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
    def test_create_metrics_server_serves(self):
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
            assert status == 200
            assert b'mi_exporter_up{device=""} 1.0' in body
        finally:
            srv.shutdown()
            srv.server_close()
            thread.join(timeout=2)

    def test_create_internal_server_serves(self):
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
            assert status == 200
            assert body == b"ok"
        finally:
            srv.shutdown()
            srv.server_close()
            thread.join(timeout=2)

    @staticmethod
    def _get(url: str) -> tuple[int, bytes]:
        from urllib.request import urlopen

        with urlopen(url) as resp:
            return resp.status, resp.read()


# --------------------------------------------------------------------------
# _serve
# --------------------------------------------------------------------------
class TestServe:
    def test_serve_runs_both_servers(self):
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
    def test_main_wires_components(self, monkeypatch):
        calls: list[str] = []

        class FakeServer:
            def server_close(self) -> None:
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
    def test_start_stop_runs_background_loop(self):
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

    def test_start_is_idempotent(self):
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
    import mi_exporter.device as device_module

    holder: dict = {}

    class Fake:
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
    def test_non_list_response_is_tolerated(self, monkeypatch):
        dev, _ = _make_device(monkeypatch, {"not": "a list"})
        reading = dev.read()
        assert reading.temperature_celsius is None
        assert reading.use_time_hours is None

    def test_non_dict_items_and_null_values_tolerated(self, monkeypatch):
        dev, _ = _make_device(
            monkeypatch,
            ["garbage", {"siid": 3, "piid": 8, "value": 22.5}, None],
        )
        reading = dev.read()
        assert reading.temperature_celsius == 22.5

    def test_bool_and_huge_values_coerced_to_none(self, monkeypatch):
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
    def test_token_masked_empty(self):
        assert DeviceSpec(ip="1.1.1.1", token="").token_masked == ""

    def test_load_config_uses_environ_defaults(self, monkeypatch):
        monkeypatch.setenv("XIAOMI_IP", "10.1.2.3")
        monkeypatch.setenv("XIAOMI_TOKEN", "f" * 32)
        cfg = config_module.load_config()
        assert cfg.listen_addr == ":8080"
        assert cfg.internal_addr == ":8081"
        assert cfg.devices[0].ip == "10.1.2.3"
