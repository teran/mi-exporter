"""Hermetic unit tests for ``mi_exporter.device`` (SPEC §5/§9, S17/S25, T03).

These tests NEVER touch a real Xiaomi device or the network. The ``python-miio``
``AirPurifierMiot`` class is patched (T03) with a fake, so every property read is a
hermetic simulation.

Contract under test (see the @qa report for the full assumed API):

- ``PROPERTY_MAP`` : the (metric, siid, piid) table from SPEC §9.
- ``DeviceReading`` : frozen dataclass with one ``float | None``/``int | None``
  field per SPEC §9 metric (temperature/humidity/PM2.5/filter/motor/fault/...).
- ``DeviceError`` : raised when the transport/property read itself fails.
- ``MiDevice(ip, token, timeout_s=5.0)`` : wraps the miIO client. Construction
  performs NO network I/O (A02).
- ``MiDevice.read() -> DeviceReading`` : reads MIoT properties and parses them
  defensively (S17/S25) — a malformed/hostile response yields ``None`` for the
  bad fields instead of crashing and is never ``eval``'d.
- ``coerce_float`` / ``coerce_int`` : defensive numeric coercers.

A hostile device is simulated by a fake ``get_properties`` returning strings,
``NaN``/``inf``, ``None``, oversized numbers, or a short/malformed list. None of
these may crash ``read()`` (S17) or trigger any unsafe deserialization (S25).
"""

from __future__ import annotations

import math
from dataclasses import fields
from typing import Any

import pytest
from hypothesis import given
from hypothesis import strategies as st

from mi_exporter import device as device_module
from mi_exporter.device import (
    AIR_PURIFIER_PROPERTY_MAP,
    EMPTY_MODEL_SPEC,
    PROPERTY_MAP,
    DeviceError,
    DeviceReading,
    MiDevice,
    all_metric_names,
    coerce_float,
    coerce_int,
    get_model_spec,
)

# Sanity: every SPEC §9 metric is represented in the property map.
EXPECTED_METRICS = {
    "temperature_celsius",
    "humidity_percent",
    "pm25_density_ugm3",
    "filter_life_percent",
    "filter_used_hours",
    "motor_speed_rpm",
    "aqi_state",
    "power",
    "mode",
    "fault",
    "use_time_hours",
}


class FakeAirPurifier:
    """Stand-in for ``miio.AirPurifierMiot``."""

    def __init__(self, ip: str = "", token: str = "", timeout: float = 5.0, **kwargs: Any) -> None:
        self.ip = ip
        self.token = token
        self.timeout = timeout
        self.model = kwargs.get("model")
        self.get_properties_calls = 0
        self.last_kwargs: dict = {}
        self._values: list | None = None
        self._error: Exception | None = None

    def set_values(self, values: list) -> FakeAirPurifier:
        self._values = values
        return self

    def set_error(self, error: Exception) -> FakeAirPurifier:
        self._error = error
        return self

    def get_properties(self, props, **kwargs):
        self.get_properties_calls += 1
        self.last_kwargs = kwargs
        if self._error is not None:
            raise self._error
        if self._values is not None:
            return self._values
        return [{"siid": p["siid"], "piid": p["piid"], "value": None} for p in props]


@pytest.fixture
def fake_airpurifier(monkeypatch):
    """Patch ``mi_exporter.device.AirPurifierMiot`` so no real network is used.

    Returns a holder dict; the created fake instance is stored under
    ``holder["instance"]`` so tests can configure it after ``MiDevice`` is built.
    """
    holder: dict = {}

    def _factory(ip: str, token: str, timeout: float = 5.0, **kwargs: Any) -> FakeAirPurifier:
        instance = FakeAirPurifier(ip, token, timeout, **kwargs)
        holder["instance"] = instance
        return instance

    monkeypatch.setattr(device_module, "AirPurifierMiot", _factory)
    return holder


def make_valid_values() -> list[dict]:
    """Return a realistic, well-formed MIoT response aligned to PROPERTY_MAP order."""
    return [
        {"siid": 3, "piid": 8, "value": 23.5},  # temperature_celsius
        {"siid": 3, "piid": 7, "value": 41},  # humidity_percent
        {"siid": 3, "piid": 6, "value": 12},  # pm25_density_ugm3
        {"siid": 4, "piid": 3, "value": 87},  # filter_life_percent
        {"siid": 4, "piid": 5, "value": 120.5},  # filter_used_hours
        {"siid": 10, "piid": 8, "value": 650},  # motor_speed_rpm
        {"siid": 13, "piid": 8, "value": 1},  # aqi_state
        {"siid": 2, "piid": 2, "value": 1},  # power
        {"siid": 2, "piid": 5, "value": 2},  # mode
        {"siid": 2, "piid": 1, "value": 0},  # fault
        {"siid": 12, "piid": 1, "value": 98},  # use_time_hours
    ]


# --------------------------------------------------------------------------
# Property map completeness (SPEC §9)
# --------------------------------------------------------------------------
class TestPropertyMap:
    def test_all_spec_metrics_present(self):
        names = {m for m, _, _ in PROPERTY_MAP}
        assert names == EXPECTED_METRICS

    def test_property_map_has_unique_siid_piid(self):
        keys = [(s, p) for _, s, p in PROPERTY_MAP]
        assert len(keys) == len(set(keys))

    def test_every_entry_has_positive_siid_piid(self):
        for _, s, p in PROPERTY_MAP:
            assert s > 0
            assert p > 0


# --------------------------------------------------------------------------
# Construction is I/O-free (A02) and forwards ip/token
# --------------------------------------------------------------------------
class TestConstruction:
    def test_construction_does_no_device_io(self, fake_airpurifier):
        MiDevice(ip="192.168.1.10", token="a" * 32)
        assert fake_airpurifier["instance"].get_properties_calls == 0

    def test_construction_passes_ip_and_token(self, fake_airpurifier):
        MiDevice(ip="10.0.0.9", token="b" * 32)
        inst = fake_airpurifier["instance"]
        assert inst.ip == "10.0.0.9"
        assert inst.token == "b" * 32

    def test_default_timeout_is_positive(self, fake_airpurifier):
        MiDevice(ip="10.0.0.9", token="b" * 32)
        assert fake_airpurifier["instance"].timeout > 0

    def test_construction_passes_baseline_model(self, fake_airpurifier):
        # SPEC baseline: Air Purifier 3H (zhimi.airpurifier.mb3) is a MIoT device.
        MiDevice(ip="10.0.0.9", token="b" * 32)
        assert fake_airpurifier["instance"].model == "zhimi.airpurifier.mb3"

    def test_construction_passes_custom_model(self, fake_airpurifier):
        # Multi-device support: each device may carry its own model, which must
        # be forwarded to AirPurifierMiot (the boundary).
        MiDevice(ip="10.0.0.9", token="b" * 32, model="zhimi.airpurifier.mb2")
        assert fake_airpurifier["instance"].model == "zhimi.airpurifier.mb2"

    def test_construction_forwards_model_positionally(self, fake_airpurifier):
        # New signature is (ip, token, model="...", timeout_s=5.0).
        MiDevice("10.0.0.9", "b" * 32, "zhimi.airpurifier.mb2")
        assert fake_airpurifier["instance"].model == "zhimi.airpurifier.mb2"


# --------------------------------------------------------------------------
# Happy path (real parsing, no mocks of the code under test)
# --------------------------------------------------------------------------
class TestReadHappyPath:
    def test_read_returns_all_fields(self, fake_airpurifier):
        dev = MiDevice(ip="1.2.3.4", token="c" * 32)
        fake_airpurifier["instance"].set_values(make_valid_values())
        reading = dev.read()

        assert isinstance(reading, DeviceReading)
        assert reading.temperature_celsius == 23.5
        assert reading.humidity_percent == 41.0
        assert reading.pm25_density_ugm3 == 12.0
        assert reading.filter_life_percent == 87.0
        assert reading.filter_used_hours == 120.5
        assert reading.motor_speed_rpm == 650.0
        assert reading.aqi_state == 1
        assert reading.power == 1
        assert reading.mode == 2
        assert reading.fault == 0
        assert reading.use_time_hours == 98.0

    def test_read_accepts_string_numerics(self, fake_airpurifier):
        vals = make_valid_values()
        vals[0] = {"siid": 3, "piid": 8, "value": "23.5"}  # temperature as str
        dev = MiDevice(ip="1.2.3.4", token="c" * 32)
        fake_airpurifier["instance"].set_values(vals)
        assert dev.read().temperature_celsius == 23.5

    def test_read_uses_miot_get_properties(self, fake_airpurifier):
        # A MIoT device reads via property_getter="get_properties" (the default
        # "get_prop" is the legacy miIO method name).
        dev = MiDevice(ip="1.2.3.4", token="c" * 32)
        fake_airpurifier["instance"].set_values(make_valid_values())
        dev.read()
        inst = fake_airpurifier["instance"]
        assert inst.get_properties_calls == 1
        assert inst.last_kwargs.get("property_getter") == "get_properties"


# --------------------------------------------------------------------------
# Failure path (X03)
# --------------------------------------------------------------------------
class TestReadFailure:
    def test_transport_error_raises_device_error(self, fake_airpurifier):
        dev = MiDevice(ip="1.2.3.4", token="c" * 32)
        fake_airpurifier["instance"].set_error(OSError("no route to host"))
        with pytest.raises(DeviceError):
            dev.read()

    def test_malformed_response_does_not_raise(self, fake_airpurifier):
        # A hostile device returns garbage; read() must not crash (S17).
        vals = make_valid_values()
        vals[0] = {"siid": 3, "piid": 8, "value": "garbage"}  # evil string
        vals[1] = {"siid": 3, "piid": 7, "value": math.nan}  # NaN
        vals[2] = {"siid": 3, "piid": 6, "value": math.inf}  # inf
        dev = MiDevice(ip="1.2.3.4", token="c" * 32)
        fake_airpurifier["instance"].set_values(vals)
        reading = dev.read()
        assert reading.temperature_celsius is None
        assert reading.humidity_percent is None
        assert reading.pm25_density_ugm3 is None
        # Remaining valid fields are still parsed:
        assert reading.filter_life_percent == 87.0


# --------------------------------------------------------------------------
# Hostile / defensive parsing (S17/S25)
# --------------------------------------------------------------------------
class TestHostileParsing:
    @pytest.mark.parametrize(
        "evil",
        [
            "__import__('os').system('true')",
            "eval('1+1')",
            "None",
            "",
            "3; DROP TABLE",
            object(),
        ],
    )
    def test_evil_values_become_none_not_crash(self, fake_airpurifier, evil):
        vals = make_valid_values()
        vals[0] = {"siid": 3, "piid": 8, "value": evil}
        dev = MiDevice(ip="1.2.3.4", token="c" * 32)
        fake_airpurifier["instance"].set_values(vals)
        reading = dev.read()
        assert reading.temperature_celsius is None
        assert reading.filter_life_percent == 87.0  # other fields intact

    def test_short_response_is_tolerated(self, fake_airpurifier):
        dev = MiDevice(ip="1.2.3.4", token="c" * 32)
        fake_airpurifier["instance"].set_values(make_valid_values()[:3])
        reading = dev.read()
        assert reading.temperature_celsius == 23.5
        assert reading.motor_speed_rpm is None

    def test_empty_response_is_tolerated(self, fake_airpurifier):
        dev = MiDevice(ip="1.2.3.4", token="c" * 32)
        fake_airpurifier["instance"].set_values([])
        reading = dev.read()
        assert reading.temperature_celsius is None
        assert reading.use_time_hours is None

    def test_out_of_range_values_coerced_to_none(self, fake_airpurifier):
        # humidity must stay in [0, 100] (S17 range validation)
        vals = make_valid_values()
        vals[1] = {"siid": 3, "piid": 7, "value": 150}  # impossible humidity
        dev = MiDevice(ip="1.2.3.4", token="c" * 32)
        fake_airpurifier["instance"].set_values(vals)
        assert dev.read().humidity_percent is None


# --------------------------------------------------------------------------
# Defensive coercers (S17)
# --------------------------------------------------------------------------
class TestCoercers:
    @given(st.floats(allow_nan=False, allow_infinity=False, min_value=-1e6, max_value=1e6))
    def test_coerce_float_finite_identity(self, value):
        assert coerce_float(value) == value

    def test_coerce_float_from_int(self):
        assert coerce_float(5) == 5.0

    def test_coerce_float_from_numeric_string(self):
        assert coerce_float("12.75") == 12.75

    @given(st.text(alphabet="notanumber", min_size=1, max_size=20))
    def test_coerce_float_garbage_is_none(self, value):
        result = coerce_float(value)
        assert result is None

    @pytest.mark.parametrize("bad", [None, object(), math.nan, math.inf, "1e999"])
    def test_coerce_float_special_is_none(self, bad):
        assert coerce_float(bad) is None

    @given(st.integers(min_value=-1000, max_value=1000))
    def test_coerce_int_identity(self, value):
        assert coerce_int(value) == value

    def test_coerce_int_from_integer_float(self):
        assert coerce_int(5.0) == 5

    def test_coerce_int_from_numeric_string(self):
        assert coerce_int("5") == 5
        assert coerce_int("5.0") == 5

    @pytest.mark.parametrize("bad", [None, "x", 1.5, math.nan, math.inf, object()])
    def test_coerce_int_garbage_is_none(self, bad):
        assert coerce_int(bad) is None


# --------------------------------------------------------------------------
# Model-driven property maps (SPEC §9)
# --------------------------------------------------------------------------
class TestModelRegistry:
    def test_get_model_spec_unknown_returns_empty(self):
        assert get_model_spec("chihuahua.petfeeder.v1") is EMPTY_MODEL_SPEC
        assert get_model_spec("chihuahua.petfeeder.v1").property_map == ()

    def test_get_model_spec_mb3_returns_air_purifier_map(self):
        spec = get_model_spec("zhimi.airpurifier.mb3")
        assert spec.property_map == AIR_PURIFIER_PROPERTY_MAP

    def test_get_model_spec_other_air_purifiers_share_map(self):
        for model in ("zhimi.airpurifier.mb3a", "zhimi.airpurifier.va1", "zhimi.airpurifier.vb2"):
            assert get_model_spec(model).property_map == AIR_PURIFIER_PROPERTY_MAP

    def test_all_metric_names_is_sorted_union_of_mb3(self):
        names = all_metric_names()
        assert set(names) == EXPECTED_METRICS
        assert names == tuple(sorted(EXPECTED_METRICS))

    def test_model_spec_is_immutable(self):
        spec = get_model_spec("zhimi.airpurifier.mb3")
        with pytest.raises(AttributeError):
            spec.property_map = ()  # type: ignore[misc]


# --------------------------------------------------------------------------
# Unmapped model: availability-only, no I/O (SPEC §9)
# --------------------------------------------------------------------------
class TestReadUnmappedModel:
    def test_unmapped_model_read_performs_no_io(self, fake_airpurifier):
        dev = MiDevice(ip="1.2.3.4", token="c" * 32, model="chihuahua.petfeeder.v1")
        reading = dev.read()
        assert isinstance(reading, DeviceReading)
        # No network I/O for an unmapped model.
        assert fake_airpurifier["instance"].get_properties_calls == 0

    def test_unmapped_model_reading_all_fields_none(self, fake_airpurifier):
        dev = MiDevice(ip="1.2.3.4", token="c" * 32, model="unknown.model.zz9")
        reading = dev.read()
        for f in fields(DeviceReading):
            assert getattr(reading, f.name) is None

    def test_mapped_sibling_model_still_reads_air_purifier_map(self, fake_airpurifier):
        dev = MiDevice(ip="1.2.3.4", token="c" * 32, model="zhimi.airpurifier.mb3a")
        fake_airpurifier["instance"].set_values(make_valid_values())
        reading = dev.read()
        assert fake_airpurifier["instance"].get_properties_calls == 1
        assert reading.temperature_celsius == 23.5
        assert reading.power == 1
