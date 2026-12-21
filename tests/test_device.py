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

# Pet-feeder model (mmgg.feeder.inland) metric names (SPEC §9 extension).
EXPECTED_PET_FEEDER_METRICS = {
    "fault",
    "pet_food_left_level",
    "indicator_light",
    "desiccant_left_time",
    "outfood_num",
    "outfood_id",
    "food_status",
    "outlet_status",
    "door_status",
    "key_lock",
    "clean_time",
}

ALL_METRICS = EXPECTED_METRICS | EXPECTED_PET_FEEDER_METRICS

# Realistic, well-formed property values (SPEC §9) shared by the fixture and
# the assertions so the tests read against the same named constants.
TEMP_C = 23.5
HUMIDITY_PCT = 41
PM25_UGM3 = 12
FILTER_LIFE_PCT = 87
FILTER_USED_HOURS = 120.5
MOTOR_SPEED_RPM = 650
AQI_STATE = 1
POWER = 1
MODE = 2
FAULT = 0
USE_TIME_HOURS = 98

COERCE_INT_VALUE = 5
COERCE_FLOAT_STR = "12.75"
COERCE_FLOAT_VALUE = 12.75

FRACTIONAL_TIMEOUT_S = 7.7
FRACTIONAL_TIMEOUT_INT = 7
DEFAULT_TIMEOUT_INT = 5
LOOKUP_SIID = 3
LOOKUP_PIID = 8
LOOKUP_VALUE_A = 10
LOOKUP_VALUE_B = 20


class FakeAirPurifier:
    """Stand-in for ``miio.AirPurifierMiot``."""

    def __init__(self, ip: str = "", token: str = "", timeout: float = 5.0, **kwargs: Any) -> None:
        """Store the constructor arguments and reset the read state."""
        self.ip = ip
        self.token = token
        self.timeout = timeout
        self.model = kwargs.get("model")
        self.get_properties_calls = 0
        self.last_kwargs: dict = {}
        self._values: list | None = None
        self._error: Exception | None = None

    def set_values(self, values: list) -> FakeAirPurifier:
        """Configure the response values returned by the next read."""
        self._values = values
        return self

    def set_error(self, error: Exception) -> FakeAirPurifier:
        """Configure an error raised by the next read."""
        self._error = error
        return self

    def get_properties(self, props, **kwargs):
        """Return the configured values, raising the configured error if any."""
        self.get_properties_calls += 1
        self.last_kwargs = kwargs
        self.last_props = props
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
        {"siid": 3, "piid": 8, "value": TEMP_C},  # temperature_celsius
        {"siid": 3, "piid": 7, "value": HUMIDITY_PCT},  # humidity_percent
        {"siid": 3, "piid": 6, "value": PM25_UGM3},  # pm25_density_ugm3
        {"siid": 4, "piid": 3, "value": FILTER_LIFE_PCT},  # filter_life_percent
        {"siid": 4, "piid": 5, "value": FILTER_USED_HOURS},  # filter_used_hours
        {"siid": 10, "piid": 8, "value": MOTOR_SPEED_RPM},  # motor_speed_rpm
        {"siid": 13, "piid": 8, "value": AQI_STATE},  # aqi_state
        {"siid": 2, "piid": 2, "value": POWER},  # power
        {"siid": 2, "piid": 5, "value": MODE},  # mode
        {"siid": 2, "piid": 1, "value": FAULT},  # fault
        {"siid": 12, "piid": 1, "value": USE_TIME_HOURS},  # use_time_hours
    ]


# --------------------------------------------------------------------------
# Property map completeness (SPEC §9)
# --------------------------------------------------------------------------
class TestPropertyMap:
    """The property map is complete and well-formed (SPEC §9)."""

    @staticmethod
    def test_all_spec_metrics_present():
        """Every SPEC §9 metric appears in the property map."""
        names = {m for m, _, _ in PROPERTY_MAP}
        assert names == EXPECTED_METRICS

    @staticmethod
    def test_property_map_has_unique_siid_piid():
        """The property map has no duplicate (siid, piid) pairs."""
        keys = [(s, p) for _, s, p in PROPERTY_MAP]
        assert len(keys) == len(set(keys))

    @staticmethod
    def test_every_entry_has_positive_siid_piid():
        """Every property map entry has a positive siid and piid."""
        for _, s, p in PROPERTY_MAP:
            assert s > 0
            assert p > 0


# --------------------------------------------------------------------------
# Construction is I/O-free (A02) and forwards ip/token
# --------------------------------------------------------------------------
class TestConstruction:
    """Construction performs no I/O and forwards ip/token/model (A02)."""

    @staticmethod
    def test_construction_does_no_device_io(fake_airpurifier):
        """Constructing a device performs no network read."""
        MiDevice(ip="192.168.1.10", token="a" * 32)
        assert fake_airpurifier["instance"].get_properties_calls == 0

    @staticmethod
    def test_construction_passes_ip_and_token(fake_airpurifier):
        """The device IP and token are forwarded to the client."""
        MiDevice(ip="10.0.0.9", token="b" * 32)
        inst = fake_airpurifier["instance"]
        assert inst.ip == "10.0.0.9"
        assert inst.token == "b" * 32

    @staticmethod
    def test_default_timeout_is_positive(fake_airpurifier):
        """The default timeout is positive."""
        MiDevice(ip="10.0.0.9", token="b" * 32)
        assert fake_airpurifier["instance"].timeout > 0

    @staticmethod
    def test_timeout_is_converted_to_int(fake_airpurifier):
        """A fractional timeout is truncated to whole seconds at the miio boundary."""
        # miio's Device.__init__ types `timeout` as int; MiDevice converts its
        # `timeout_s: float` before forwarding (keeps the public API float while
        # satisfying the strict mypy arg-type check).
        MiDevice(ip="10.0.0.9", token="b" * 32, timeout_s=FRACTIONAL_TIMEOUT_S)
        inst = fake_airpurifier["instance"]
        assert inst.timeout == FRACTIONAL_TIMEOUT_INT
        assert isinstance(inst.timeout, int)

    @staticmethod
    def test_construction_passes_baseline_model(fake_airpurifier):
        """The baseline model is forwarded by default."""
        # SPEC baseline: Air Purifier 3H (zhimi.airpurifier.mb3) is a MIoT device.
        MiDevice(ip="10.0.0.9", token="b" * 32)
        assert fake_airpurifier["instance"].model == "zhimi.airpurifier.mb3"

    @staticmethod
    def test_construction_passes_custom_model(fake_airpurifier):
        """A custom model is forwarded to the client."""
        # Multi-device support: each device may carry its own model, which must
        # be forwarded to AirPurifierMiot (the boundary).
        MiDevice(ip="10.0.0.9", token="b" * 32, model="zhimi.airpurifier.mb2")
        assert fake_airpurifier["instance"].model == "zhimi.airpurifier.mb2"

    @staticmethod
    def test_construction_forwards_model_positionally(fake_airpurifier):
        """The model is forwarded when passed positionally."""
        # New signature is (ip, token, model="...", timeout_s=5.0).
        MiDevice("10.0.0.9", "b" * 32, "zhimi.airpurifier.mb2")
        assert fake_airpurifier["instance"].model == "zhimi.airpurifier.mb2"


# --------------------------------------------------------------------------
# Happy path (real parsing, no mocks of the code under test)
# --------------------------------------------------------------------------
class TestReadHappyPath:
    """``read`` parses a well-formed response into every field."""

    @staticmethod
    def test_read_returns_all_fields(fake_airpurifier):
        """A well-formed response populates every reading field."""
        dev = MiDevice(ip="1.2.3.4", token="c" * 32)
        fake_airpurifier["instance"].set_values(make_valid_values())
        reading = dev.read()

        assert isinstance(reading, DeviceReading)
        assert reading.temperature_celsius == pytest.approx(TEMP_C)
        assert reading.humidity_percent == pytest.approx(HUMIDITY_PCT)
        assert reading.pm25_density_ugm3 == pytest.approx(PM25_UGM3)
        assert reading.filter_life_percent == pytest.approx(FILTER_LIFE_PCT)
        assert reading.filter_used_hours == pytest.approx(FILTER_USED_HOURS)
        assert reading.motor_speed_rpm == pytest.approx(MOTOR_SPEED_RPM)
        assert reading.aqi_state == AQI_STATE
        assert reading.power == POWER
        assert reading.mode == MODE
        assert reading.fault == FAULT
        assert reading.use_time_hours == pytest.approx(USE_TIME_HOURS)

    @staticmethod
    def test_read_accepts_string_numerics(fake_airpurifier):
        """Numeric values given as strings are parsed as floats."""
        vals = make_valid_values()
        vals[0] = {"siid": 3, "piid": 8, "value": str(TEMP_C)}  # temperature as str
        dev = MiDevice(ip="1.2.3.4", token="c" * 32)
        fake_airpurifier["instance"].set_values(vals)
        assert dev.read().temperature_celsius == pytest.approx(TEMP_C)

    @staticmethod
    def test_read_uses_miot_get_properties(fake_airpurifier):
        """A MIoT device is read via the ``get_properties`` method."""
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
    """``read`` raises on transport errors but tolerates malformed data."""

    @staticmethod
    def test_transport_error_raises_device_error(fake_airpurifier):
        """A transport error is surfaced as ``DeviceError``."""
        dev = MiDevice(ip="1.2.3.4", token="c" * 32)
        fake_airpurifier["instance"].set_error(OSError("no route to host"))
        with pytest.raises(DeviceError):
            dev.read()

    @staticmethod
    def test_malformed_response_does_not_raise(fake_airpurifier):
        """Malformed values yield ``None`` instead of crashing (S17)."""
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
        assert reading.filter_life_percent == pytest.approx(FILTER_LIFE_PCT)


# --------------------------------------------------------------------------
# Hostile / defensive parsing (S17/S25)
# --------------------------------------------------------------------------
class TestHostileParsing:
    """``read`` defensively handles hostile device responses (S17/S25)."""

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
    @staticmethod
    def test_evil_values_become_none_not_crash(fake_airpurifier, evil):
        """Evil values become ``None`` without crashing."""
        vals = make_valid_values()
        vals[0] = {"siid": 3, "piid": 8, "value": evil}
        dev = MiDevice(ip="1.2.3.4", token="c" * 32)
        fake_airpurifier["instance"].set_values(vals)
        reading = dev.read()
        assert reading.temperature_celsius is None
        assert reading.filter_life_percent == pytest.approx(FILTER_LIFE_PCT)  # other fields intact

    @staticmethod
    def test_short_response_is_tolerated(fake_airpurifier):
        """A short response still parses the present fields."""
        dev = MiDevice(ip="1.2.3.4", token="c" * 32)
        fake_airpurifier["instance"].set_values(make_valid_values()[:3])
        reading = dev.read()
        assert reading.temperature_celsius == pytest.approx(TEMP_C)
        assert reading.motor_speed_rpm is None

    @staticmethod
    def test_empty_response_is_tolerated(fake_airpurifier):
        """An empty response leaves every field ``None``."""
        dev = MiDevice(ip="1.2.3.4", token="c" * 32)
        fake_airpurifier["instance"].set_values([])
        reading = dev.read()
        assert reading.temperature_celsius is None
        assert reading.use_time_hours is None

    @staticmethod
    def test_out_of_range_values_coerced_to_none(fake_airpurifier):
        """Out-of-range values (e.g. humidity) are coerced to ``None``."""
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
    """The defensive ``coerce_float`` / ``coerce_int`` coercers (S17)."""

    @staticmethod
    @given(st.floats(allow_nan=False, allow_infinity=False, min_value=-1e6, max_value=1e6))
    def test_coerce_float_finite_identity(value):
        """Finite floats pass through unchanged."""
        assert coerce_float(value) == value

    @staticmethod
    def test_coerce_float_from_int():
        """An int is coerced to the equivalent float."""
        assert coerce_float(COERCE_INT_VALUE) == pytest.approx(COERCE_INT_VALUE)

    @staticmethod
    def test_coerce_float_from_numeric_string():
        """A numeric string is coerced to a float."""
        assert coerce_float(COERCE_FLOAT_STR) == pytest.approx(COERCE_FLOAT_VALUE)

    @staticmethod
    @given(st.text(alphabet="notanumber", min_size=1, max_size=20))
    def test_coerce_float_garbage_is_none(value):
        """Garbage input is coerced to ``None``."""
        result = coerce_float(value)
        assert result is None

    @pytest.mark.parametrize("bad", [None, object(), math.nan, math.inf, "1e999"])
    @staticmethod
    def test_coerce_float_special_is_none(bad):
        """Special float inputs are coerced to ``None``."""
        assert coerce_float(bad) is None

    @staticmethod
    @given(st.integers(min_value=-1000, max_value=1000))
    def test_coerce_int_identity(value):
        """Integers pass through unchanged."""
        assert coerce_int(value) == value

    @staticmethod
    def test_coerce_int_from_integer_float():
        """An integer-valued float is coerced to an int."""
        assert coerce_int(float(COERCE_INT_VALUE)) == COERCE_INT_VALUE

    @staticmethod
    def test_coerce_int_from_numeric_string():
        """A numeric string is coerced to an int."""
        assert coerce_int(str(COERCE_INT_VALUE)) == COERCE_INT_VALUE
        assert coerce_int(f"{COERCE_INT_VALUE}.0") == COERCE_INT_VALUE

    @pytest.mark.parametrize("bad", [None, "x", "1.5", "-2.5", 1.5, math.nan, math.inf, object()])
    @staticmethod
    def test_coerce_int_garbage_is_none(bad):
        """Garbage input is coerced to ``None``."""
        assert coerce_int(bad) is None


# --------------------------------------------------------------------------
# Model-driven property maps (SPEC §9)
# --------------------------------------------------------------------------
class TestModelRegistry:
    """The model registry maps device models to property maps (SPEC §9)."""

    @staticmethod
    def test_get_model_spec_unknown_returns_empty():
        """An unknown model resolves to the empty spec."""
        assert get_model_spec("chihuahua.petfeeder.v1") is EMPTY_MODEL_SPEC
        assert get_model_spec("chihuahua.petfeeder.v1").property_map == ()

    @staticmethod
    def test_get_model_spec_mb3_returns_air_purifier_map():
        """The mb3 model resolves to the air purifier property map."""
        spec = get_model_spec("zhimi.airpurifier.mb3")
        assert spec.property_map == AIR_PURIFIER_PROPERTY_MAP

    @staticmethod
    def test_get_model_spec_other_air_purifiers_share_map():
        """Other air purifier models share the same property map."""
        for model in ("zhimi.airpurifier.mb3a", "zhimi.airpurifier.va1", "zhimi.airpurifier.vb2"):
            assert get_model_spec(model).property_map == AIR_PURIFIER_PROPERTY_MAP

    @staticmethod
    def test_all_metric_names_is_sorted_union_of_mb3():
        """``all_metric_names`` is the sorted union of all registered models."""
        names = all_metric_names()
        assert set(names) == ALL_METRICS
        assert names == tuple(sorted(ALL_METRICS))

    @staticmethod
    def test_model_spec_is_immutable():
        """A model spec property map cannot be reassigned."""
        spec = get_model_spec("zhimi.airpurifier.mb3")
        with pytest.raises(AttributeError):
            spec.property_map = ()  # type: ignore[misc]


# --------------------------------------------------------------------------
# Unmapped model: availability-only, no I/O (SPEC §9)
# --------------------------------------------------------------------------
class TestReadUnmappedModel:
    """Unmapped models expose availability only, with no I/O (SPEC §9)."""

    @staticmethod
    def test_unmapped_model_read_performs_no_io(fake_airpurifier):
        """Reading an unmapped model performs no device I/O."""
        dev = MiDevice(ip="1.2.3.4", token="c" * 32, model="chihuahua.petfeeder.v1")
        reading = dev.read()
        assert isinstance(reading, DeviceReading)
        # No network I/O for an unmapped model.
        assert fake_airpurifier["instance"].get_properties_calls == 0

    @staticmethod
    def test_unmapped_model_reading_all_fields_none(fake_airpurifier):
        """An unmapped model reading has every field ``None``."""
        dev = MiDevice(ip="1.2.3.4", token="c" * 32, model="unknown.model.zz9")
        reading = dev.read()
        for f in fields(DeviceReading):
            assert getattr(reading, f.name) is None

    @staticmethod
    def test_mapped_sibling_model_still_reads_air_purifier_map(fake_airpurifier):
        """A mapped sibling model still reads via the air purifier map."""
        dev = MiDevice(ip="1.2.3.4", token="c" * 32, model="zhimi.airpurifier.mb3a")
        fake_airpurifier["instance"].set_values(make_valid_values())
        reading = dev.read()
        assert fake_airpurifier["instance"].get_properties_calls == 1
        assert reading.temperature_celsius == pytest.approx(TEMP_C)
        assert reading.power == POWER


# --------------------------------------------------------------------------
# Guards added by @qa to kill surviving mutations in device.py
# --------------------------------------------------------------------------
class TestMutationGuards:
    """Additional edge/error tests to eliminate surviving mutants."""

    @staticmethod
    def test_default_timeout_is_5_seconds(fake_airpurifier):
        """The default timeout is exactly 5 s (kills timeout-default mutant)."""
        MiDevice(ip="10.0.0.9", token="b" * 32)
        assert fake_airpurifier["instance"].timeout == DEFAULT_TIMEOUT_INT

    @staticmethod
    def test_read_passes_property_map_as_props(fake_airpurifier):
        """``get_properties`` receives the exact (siid, piid) property map."""
        dev = MiDevice(ip="1.2.3.4", token="c" * 32)
        fake_airpurifier["instance"].set_values(make_valid_values())
        dev.read()
        inst = fake_airpurifier["instance"]
        expected = [{"siid": siid, "piid": piid} for _, siid, piid in AIR_PURIFIER_PROPERTY_MAP]
        assert inst.last_props == expected

    @staticmethod
    def test_transport_error_message_preserves_cause(fake_airpurifier):
        """The DeviceError message includes the underlying transport error."""
        dev = MiDevice(ip="1.2.3.4", token="c" * 32)
        fake_airpurifier["instance"].set_error(OSError("no route to host"))
        with pytest.raises(DeviceError) as excinfo:
            dev.read()
        assert "no route to host" in str(excinfo.value)

    @staticmethod
    def test_humidity_zero_is_accepted(fake_airpurifier):
        """Humidity of exactly 0 % is a valid reading (kills lower-bound mutants)."""
        vals = make_valid_values()
        vals[1] = {"siid": 3, "piid": 7, "value": 0}
        dev = MiDevice(ip="1.2.3.4", token="c" * 32)
        fake_airpurifier["instance"].set_values(vals)
        assert dev.read().humidity_percent == pytest.approx(0.0)

    @staticmethod
    def test_humidity_100_is_accepted(fake_airpurifier):
        """Humidity of exactly 100 % is a valid reading (kills upper-bound mutant)."""
        vals = make_valid_values()
        vals[1] = {"siid": 3, "piid": 7, "value": 100}
        dev = MiDevice(ip="1.2.3.4", token="c" * 32)
        fake_airpurifier["instance"].set_values(vals)
        assert dev.read().humidity_percent == pytest.approx(100.0)

    @staticmethod
    def test_item_missing_one_key_is_ignored(fake_airpurifier):
        """A response item with a missing siid/piid is ignored (kills or-mutant)."""
        # The first item omits "piid" (siid=3, piid=None). Under the correct
        # `and` condition it is skipped, so temperature stays None.
        dev = MiDevice(ip="1.2.3.4", token="c" * 32)
        fake_airpurifier["instance"].set_values([{"siid": 3, "piid": None, "value": TEMP_C}])
        assert dev.read().temperature_celsius is None

    @staticmethod
    def test_item_missing_other_key_is_ignored(fake_airpurifier):
        """A response item with siid=None and piid present is ignored."""
        dev = MiDevice(ip="1.2.3.4", token="c" * 32)
        fake_airpurifier["instance"].set_values([{"siid": None, "piid": 8, "value": TEMP_C}])
        assert dev.read().temperature_celsius is None


# --------------------------------------------------------------------------
# _lookup_value: pure response-item matcher used by read()
# --------------------------------------------------------------------------
class TestLookupValue:
    """``_lookup_value`` picks the matching item value, else ``None``."""

    @staticmethod
    def test_lookup_returns_last_matching_value():
        """The last matching item's value is returned."""
        raw = [
            {"siid": 3, "piid": 8, "value": 10},
            {"siid": 3, "piid": 8, "value": 20},
            {"siid": 4, "piid": 3, "value": 30},
        ]
        assert device_module._lookup_value(raw, LOOKUP_SIID, LOOKUP_PIID) == LOOKUP_VALUE_B

    @staticmethod
    def test_lookup_no_match_returns_none():
        """No matching item yields ``None`` (kills result-default mutant)."""
        raw = [{"siid": 3, "piid": 8, "value": 10}]
        assert device_module._lookup_value(raw, 9, 9) is None

    @staticmethod
    def test_lookup_non_list_returns_none():
        """A non-list response yields ``None``."""
        assert device_module._lookup_value(None, LOOKUP_SIID, LOOKUP_PIID) is None
        assert device_module._lookup_value({"siid": 3}, LOOKUP_SIID, LOOKUP_PIID) is None

    @staticmethod
    def test_lookup_ignores_non_dict_items():
        """Non-dict items are skipped."""
        raw = [{"siid": 3, "piid": 8, "value": 10}, "garbage", 42]
        assert device_module._lookup_value(raw, LOOKUP_SIID, LOOKUP_PIID) == LOOKUP_VALUE_A
        assert device_module._lookup_value(["garbage", 42], LOOKUP_SIID, LOOKUP_PIID) is None

    @staticmethod
    def test_lookup_partial_match_is_ignored():
        """An item matching only siid or only piid is not returned."""
        raw = [
            {"siid": 3, "piid": 999, "value": 10},
            {"siid": 999, "piid": 8, "value": 11},
        ]
        assert device_module._lookup_value(raw, LOOKUP_SIID, LOOKUP_PIID) is None


# --------------------------------------------------------------------------
# Pet-feeder model (mmgg.feeder.inland) — SPEC §9 extension
# --------------------------------------------------------------------------
PET_FEEDER_MODEL = "mmgg.feeder.inland"

# The exact number of verified pet-feeder properties.
PET_FEEDER_MAP_LENGTH = 11

# The exact verified (metric, siid, piid) surface of mmgg.feeder.inland.
# HARDCODED here (NOT imported) so a wrong/omitted/extra entry in the
# implementation's map is caught instead of being tautologically true.
EXPECTED_PET_FEEDER_PROPERTY_MAP: tuple[tuple[str, int, int], ...] = (
    ("fault", 2, 1),
    ("pet_food_left_level", 2, 6),
    ("indicator_light", 3, 1),
    ("desiccant_left_time", 11, 2),
    ("outfood_num", 4, 4),
    ("outfood_id", 4, 5),
    ("food_status", 4, 7),
    ("outlet_status", 4, 8),
    ("door_status", 4, 9),
    ("key_lock", 6, 1),
    ("clean_time", 8, 1),
)

# Properties the real device reports with an error code (2550 / -4004) and so
# must NEVER be mapped or exposed.
PET_FEEDER_EXCLUDED: set[tuple[str, int, int]] = {
    ("led_control", 9, 1),
    ("country_code", 9, 13),
}

# Realistic well-formed integer values (all pet-feeder values are integers).
PET_FEEDER_FAULT = 0
PET_FOOD_LEFT_LEVEL = 60
INDICATOR_LIGHT = 1
DESICCANT_LEFT_TIME = 120
OUTFOOD_NUM = 3
OUTFOOD_ID = 5
FOOD_STATUS = 1
OUTLET_STATUS = 1
DOOR_STATUS = 0
KEY_LOCK = 0
CLEAN_TIME = 42


def make_pet_feeder_values() -> list[dict]:
    """Return a well-formed MIoT response aligned to the pet-feeder map."""
    return [
        {"siid": 2, "piid": 1, "value": PET_FEEDER_FAULT},  # fault
        {"siid": 2, "piid": 6, "value": PET_FOOD_LEFT_LEVEL},  # pet_food_left_level
        {"siid": 3, "piid": 1, "value": INDICATOR_LIGHT},  # indicator_light
        {"siid": 11, "piid": 2, "value": DESICCANT_LEFT_TIME},  # desiccant_left_time
        {"siid": 4, "piid": 4, "value": OUTFOOD_NUM},  # outfood_num
        {"siid": 4, "piid": 5, "value": OUTFOOD_ID},  # outfood_id
        {"siid": 4, "piid": 7, "value": FOOD_STATUS},  # food_status
        {"siid": 4, "piid": 8, "value": OUTLET_STATUS},  # outlet_status
        {"siid": 4, "piid": 9, "value": DOOR_STATUS},  # door_status
        {"siid": 6, "piid": 1, "value": KEY_LOCK},  # key_lock
        {"siid": 8, "piid": 1, "value": CLEAN_TIME},  # clean_time
    ]


class TestPetFeederRegistry:
    """The pet-feeder model maps to its exact verified property set (SPEC §9)."""

    @staticmethod
    def test_get_model_spec_pet_feeder_returns_expected_map():
        """``mmgg.feeder.inland`` resolves to exactly the 11 verified properties."""
        spec = get_model_spec(PET_FEEDER_MODEL)
        assert set(spec.property_map) == set(EXPECTED_PET_FEEDER_PROPERTY_MAP)

    @staticmethod
    def test_pet_feeder_map_has_exactly_eleven_entries():
        """The pet-feeder map has exactly 11 entries (no more, no less)."""
        spec = get_model_spec(PET_FEEDER_MODEL)
        assert len(spec.property_map) == PET_FEEDER_MAP_LENGTH

    @staticmethod
    def test_pet_feeder_excludes_led_control_and_country_code():
        """The broken led_control/country_code properties are NOT mapped."""
        mapped = set(get_model_spec(PET_FEEDER_MODEL).property_map)
        assert not mapped & PET_FEEDER_EXCLUDED

    @staticmethod
    def test_pet_feeder_map_has_no_duplicate_siid_piid():
        """The pet-feeder map has no duplicate (siid, piid) pairs."""
        keys = [(s, p) for _, s, p in get_model_spec(PET_FEEDER_MODEL).property_map]
        assert len(keys) == len(set(keys))

    @staticmethod
    def test_pet_feeder_is_distinct_from_air_purifier():
        """The pet-feeder model does not share the air-purifier map."""
        assert get_model_spec(PET_FEEDER_MODEL).property_map != AIR_PURIFIER_PROPERTY_MAP


class TestPetFeederReading:
    """``DeviceReading`` carries the pet-feeder fields, int-coerced (SPEC §9)."""

    @staticmethod
    def test_reading_has_all_pet_feeder_fields():
        """Every pet-feeder metric has a corresponding reading field."""
        names = {f.name for f in fields(DeviceReading)}
        for metric in EXPECTED_PET_FEEDER_METRICS:
            assert metric in names, f"missing DeviceReading field {metric!r}"

    @staticmethod
    def test_reading_fields_are_int_typed():
        """All pet-feeder reading fields are integer-typed (coerce_int path)."""
        types = {f.name: f.type for f in fields(DeviceReading)}
        for metric in EXPECTED_PET_FEEDER_METRICS:
            assert types[metric] == "int | None", f"{metric} not int|None: {types[metric]}"


class TestPetFeederReadHappyPath:
    """``read`` parses a well-formed pet-feeder response (real parsing, T03)."""

    @staticmethod
    def test_read_returns_all_pet_feeder_fields(fake_airpurifier):
        """A well-formed response populates every pet-feeder field."""
        dev = MiDevice(ip="1.2.3.4", token="c" * 32, model=PET_FEEDER_MODEL)
        fake_airpurifier["instance"].set_values(make_pet_feeder_values())
        reading = dev.read()
        assert isinstance(reading, DeviceReading)
        assert reading.fault == PET_FEEDER_FAULT
        assert reading.pet_food_left_level == PET_FOOD_LEFT_LEVEL
        assert reading.indicator_light == INDICATOR_LIGHT
        assert reading.desiccant_left_time == DESICCANT_LEFT_TIME
        assert reading.outfood_num == OUTFOOD_NUM
        assert reading.outfood_id == OUTFOOD_ID
        assert reading.food_status == FOOD_STATUS
        assert reading.outlet_status == OUTLET_STATUS
        assert reading.door_status == DOOR_STATUS
        assert reading.key_lock == KEY_LOCK
        assert reading.clean_time == CLEAN_TIME
        # Every pet-feeder value must stay an int (kills any mutant that routes a
        # pet-feeder metric through coerce_float).
        for name in EXPECTED_PET_FEEDER_METRICS:
            assert isinstance(getattr(reading, name), int)
        # Air-purifier-only fields stay absent for a pet feeder.
        assert reading.temperature_celsius is None

    @staticmethod
    def test_read_requests_exact_pet_feeder_props(fake_airpurifier):
        """``get_properties`` receives exactly the pet-feeder (siid, piid) map."""
        dev = MiDevice(ip="1.2.3.4", token="c" * 32, model=PET_FEEDER_MODEL)
        fake_airpurifier["instance"].set_values(make_pet_feeder_values())
        dev.read()
        requested = {(p["siid"], p["piid"]) for p in fake_airpurifier["instance"].last_props}
        expected = {(s, p) for _, s, p in EXPECTED_PET_FEEDER_PROPERTY_MAP}
        assert requested == expected

    @staticmethod
    def test_read_does_not_request_excluded_properties(fake_airpurifier):
        """The broken led_control/country_code properties are never requested."""
        dev = MiDevice(ip="1.2.3.4", token="c" * 32, model=PET_FEEDER_MODEL)
        fake_airpurifier["instance"].set_values(make_pet_feeder_values())
        dev.read()
        requested = {p["siid"] for p in fake_airpurifier["instance"].last_props}
        excluded_siids = {s for _, s, _ in PET_FEEDER_EXCLUDED}
        assert not requested & excluded_siids

    @staticmethod
    def test_air_purifier_reading_has_pet_feeder_fields_none(fake_airpurifier):
        """An air-purifier reading leaves pet-feeder fields None (no contamination)."""
        dev = MiDevice(ip="1.2.3.4", token="c" * 32)  # default mb3
        fake_airpurifier["instance"].set_values(
            [{"siid": 3, "piid": 8, "value": 23.5}]  # temperature only
        )
        reading = dev.read()
        assert reading.pet_food_left_level is None
        assert reading.indicator_light is None
        assert reading.clean_time is None


class TestPetFeederHostileParsing:
    """Hostile pet-feeder values become ``None``, never crash (S17/S25)."""

    @pytest.mark.parametrize(
        "evil",
        [
            "__import__('os').system('true')",
            "eval('1+1')",
            "None",
            "",
            "3; DROP TABLE",
            object(),
            True,  # bool -> coerce_int None
            1.5,  # non-integer float -> coerce_int None (NOT float coercion)
        ],
    )
    @staticmethod
    def test_evil_pet_feeder_values_become_none(fake_airpurifier, evil):
        """Evil values yield None without crashing (S17/S25)."""
        vals = make_pet_feeder_values()
        vals[1] = {"siid": 2, "piid": 6, "value": evil}  # pet_food_left_level
        dev = MiDevice(ip="1.2.3.4", token="c" * 32, model=PET_FEEDER_MODEL)
        fake_airpurifier["instance"].set_values(vals)
        reading = dev.read()
        assert reading.pet_food_left_level is None
        # Other pet-feeder fields remain intact.
        assert reading.indicator_light == INDICATOR_LIGHT

    @staticmethod
    def test_fractional_string_is_none(fake_airpurifier):
        """A fractional numeric string is rejected (int coercion, not float)."""
        vals = make_pet_feeder_values()
        vals[2] = {"siid": 3, "piid": 1, "value": "3.7"}  # indicator_light
        dev = MiDevice(ip="1.2.3.4", token="c" * 32, model=PET_FEEDER_MODEL)
        fake_airpurifier["instance"].set_values(vals)
        assert dev.read().indicator_light is None
