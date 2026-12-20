"""Supplementary hermetic tests for the composition root (SPEC §5, O01, A02).

These cover the wiring and lifecycle code that the module-level unit tests do
not reach: ``main()``, ``create_*_server``, ``_parse_addr``, ``_setup_logging``,
``_serve``, the background poller loop, and the defensive ``MiDevice.read``
branches. Everything is hermetic — no network, no real device (T03).
"""

from __future__ import annotations

import json
import logging
import threading
import time
from http.server import HTTPStatus
from urllib.error import HTTPError
from urllib.request import urlopen

import pytest
from prometheus_client import CollectorRegistry

from mi_exporter import config as config_module
from mi_exporter import device as device_module
from mi_exporter import server as server_module
from mi_exporter.config import Config, DeviceSpec
from mi_exporter.device import DeviceError, DeviceReading, MiDevice
from mi_exporter.poller import Poller, PollerManager, Snapshot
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
            # A bare port (no host, no leading colon) still binds all interfaces.
            ("8080", ("0.0.0.0", 8080)),
            # A host containing colons is split at the LAST colon (rpartition).
            ("[::1]:8080", ("[::1]", 8080)),
        ],
    )
    @staticmethod
    def test_parse_addr(addr, expected):
        """``_parse_addr`` parses the address string."""
        assert _parse_addr(addr) == expected

    @staticmethod
    def test_parse_addr_leading_colon_must_be_a_valid_port():
        """A leading colon means bind-all-interfaces on the given port."""
        assert _parse_addr(":8080") == ("0.0.0.0", 8080)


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

    @staticmethod
    def test_setup_logging_invalid_level_falls_back_to_info():
        """An unknown level falls back to INFO rather than crashing."""
        _setup_logging("bogus", "text")
        assert logging.getLogger().level == logging.INFO
        _setup_logging("info", "text")  # reset for other tests

    @staticmethod
    def test_setup_logging_json_format():
        """JSON logging emits the exact ts/level/logger/message payload."""
        _setup_logging("info", "json")
        root = logging.getLogger()
        fmt = root.handlers[-1].formatter
        record = logging.LogRecord(
            "my.logger", logging.INFO, "file.py", 1, "hello world", None, None
        )
        data = json.loads(fmt.format(record))
        assert set(data) == {"ts", "level", "logger", "message"}
        assert data["level"] == "INFO"
        assert data["logger"] == "my.logger"
        assert data["message"] == "hello world"
        assert data["ts"]
        _setup_logging("info", "text")  # reset for other tests

    @staticmethod
    def test_setup_logging_text_format():
        """Text logging renders level, logger and message in the output."""
        _setup_logging("info", "text")
        root = logging.getLogger()
        fmt = root.handlers[-1].formatter
        record = logging.LogRecord(
            "my.logger", logging.INFO, "file.py", 1, "hello world", None, None
        )
        out = fmt.format(record)
        assert out.endswith("hello world")
        assert "INFO" in out
        assert "my.logger" in out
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
    def test_create_internal_server_binds_manager_for_readyz():
        """The internal server reports 503 on /readyz when a device is down."""
        device = FakeDevice().fail()
        poller = Poller(device, interval_s=1.0)
        poller.poll_once()
        mgr = PollerManager([poller])
        srv = create_internal_server("127.0.0.1:0", mgr)
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        try:
            host, port = srv.server_address
            try:
                urlopen(f"http://{host}:{port}/readyz")
                raise AssertionError("expected 503")
            except HTTPError as exc:
                assert exc.code == HTTPStatus.SERVICE_UNAVAILABLE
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

    @staticmethod
    def test_serve_starts_internal_thread_as_daemon():
        """``_serve`` runs the internal server on a daemon thread named ``internal-server``."""
        device = FakeDevice().succeed()
        poller = Poller(device, interval_s=1.0)
        mgr = PollerManager([poller])
        metrics = create_metrics_server("127.0.0.1:0")
        internal = create_internal_server("127.0.0.1:0", mgr)
        # Caller thread is NOT a daemon, so the internal thread must be explicitly
        # marked daemon by ``_serve`` (it must not merely inherit the caller flag).
        thread = threading.Thread(target=_serve, args=(metrics, internal), daemon=False)
        thread.start()
        try:
            time.sleep(0.1)
            internal_thread = next(t for t in threading.enumerate() if t.name == "internal-server")
            assert internal_thread.daemon is True
            metrics.shutdown()  # unblock the blocking serve_forever
        finally:
            thread.join(timeout=5)
            metrics.server_close()
            internal.server_close()
        assert not thread.is_alive()


# --------------------------------------------------------------------------
# main() composition root
# --------------------------------------------------------------------------
# Reusable stand-ins for ``main``'s collaborators so the wiring tests can
# assert the exact arguments handed to each (no network, no device, T03).
class _FakeDeviceStub:
    """Minimal device stand-in returned by the MiDevice mock."""

    @staticmethod
    def read():
        return DeviceReading(temperature_celsius=20.0)


class _FakePoller:
    """A stand-in Poller that only carries the device label."""

    def __init__(self, device, interval_s, cache=None, key=""):
        self._key = key

    @property
    def key(self) -> str:
        return self._key

    @staticmethod
    def start() -> None:
        pass

    @staticmethod
    def stop() -> None:
        pass

    @staticmethod
    def snapshot() -> Snapshot:
        return Snapshot(up=True, reading=DeviceReading(temperature_celsius=20.0))


class _FakeManager:
    """A stand-in PollerManager that consumes its pollers lazily."""

    def __init__(self, pollers):
        self._pollers = tuple(pollers)

    @staticmethod
    def start() -> None:
        pass

    @staticmethod
    def stop() -> None:
        pass


class _FakeServer:
    """A minimal stand-in for the HTTPServer type."""

    @staticmethod
    def server_close() -> None:
        pass


class _FakeLogger:
    """A stand-in logger that records every ``info`` call."""

    def __init__(self, sink):
        self._sink = sink

    def info(self, *args):
        self._sink.append(args)


@pytest.fixture
def main_wiring(monkeypatch):
    """Monkeypatch ``server`` deps to capture ``main`` wiring; returns captures + cfg."""
    captures = {
        "mi": [],
        "pollers": [],
        "register": [],
        "metrics": [],
        "internal": [],
        "serve": [],
        "setup_logging": [],
        "info": [],
        "managers": [],
        "metrics_servers": [],
        "internal_servers": [],
    }
    cfg = Config(
        listen_addr="127.0.0.1:9001",
        internal_addr="127.0.0.1:9002",
        devices=(
            DeviceSpec(ip="10.0.0.5", token="a" * 32, name="living"),
            DeviceSpec(ip="10.0.0.6", token="b" * 32, name="bedroom"),
        ),
    )

    def fake_midevice(ip, token, model, timeout_s):
        captures["mi"].append((ip, token, model, timeout_s))
        return _FakeDeviceStub()

    def fake_poller(device, interval_s, cache=None, key=""):
        captures["pollers"].append((key, interval_s))
        return _FakePoller(device, interval_s, key=key)

    def fake_register(manager, registry=None):
        captures["register"].append(manager)

    def fake_metrics_server(addr, registry=None):
        captures["metrics"].append(addr)
        srv = _FakeServer()
        captures["metrics_servers"].append(srv)
        return srv

    def fake_internal_server(addr, manager):
        captures["internal"].append((addr, manager))
        srv = _FakeServer()
        captures["internal_servers"].append(srv)
        return srv

    def fake_serve(metrics, internal):
        captures["serve"].append((metrics, internal))

    def fake_setup_logging(log_level, log_format):
        captures["setup_logging"].append((log_level, log_format))

    real_getlogger = logging.getLogger

    def fake_getlogger(name=None):
        if name == "mi_exporter":
            return _FakeLogger(captures["info"])
        return real_getlogger(name)

    monkeypatch.setattr(server_module, "load_config", lambda: cfg)
    monkeypatch.setattr(server_module, "MiDevice", fake_midevice)
    monkeypatch.setattr(server_module, "Poller", fake_poller)

    def fake_manager(pollers):
        mgr = _FakeManager(pollers)
        captures["managers"].append(mgr)
        return mgr

    monkeypatch.setattr(server_module, "PollerManager", fake_manager)
    monkeypatch.setattr(server_module, "register_metrics", fake_register)
    monkeypatch.setattr(server_module, "create_metrics_server", fake_metrics_server)
    monkeypatch.setattr(server_module, "create_internal_server", fake_internal_server)
    monkeypatch.setattr(server_module, "_serve", fake_serve)
    monkeypatch.setattr(server_module, "_setup_logging", fake_setup_logging)
    monkeypatch.setattr(server_module.logging, "getLogger", fake_getlogger)

    main()
    return captures, cfg


class TestMain:
    """``main`` wires the components together."""

    @staticmethod
    def test_main_wiring_logging(main_wiring):
        """``main`` forwards the config log settings and logs startup messages."""
        captures, cfg = main_wiring
        assert captures["setup_logging"] == [(cfg.log_level, cfg.log_format)]
        assert captures["info"][0] == (
            "starting mi-exporter with %d device(s): %s",
            len(cfg.devices),
            ", ".join(spec.label for spec in cfg.devices),
        )
        assert captures["info"][1] == (
            "serving %d device(s) on %s, /healthz /readyz on %s",
            len(cfg.devices),
            cfg.listen_addr,
            cfg.internal_addr,
        )

    @staticmethod
    def test_main_wiring_devices(main_wiring):
        """``main`` builds one MiDevice per spec and keys each poller by label."""
        captures, cfg = main_wiring
        specs = cfg.devices
        assert captures["mi"] == [
            (specs[0].ip, specs[0].token, specs[0].model, 5.0),
            (specs[1].ip, specs[1].token, specs[1].model, 5.0),
        ]
        assert captures["pollers"] == [
            ("living", specs[0].poll_interval_s or cfg.poll_interval_s),
            ("bedroom", specs[1].poll_interval_s or cfg.poll_interval_s),
        ]

    @staticmethod
    def test_main_wiring_servers(main_wiring):
        """``main`` threads the manager and config addresses through the servers."""
        captures, cfg = main_wiring
        manager = captures["managers"][0]
        assert captures["register"] == [manager]
        assert captures["internal"][0][1] is manager
        assert captures["metrics"] == [cfg.listen_addr]
        assert captures["internal"][0][0] == cfg.internal_addr
        assert captures["serve"] == [
            (captures["metrics_servers"][0], captures["internal_servers"][0])
        ]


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
