"""Device access: a defensive wrapper around ``python-miio`` (SPEC §5/§9).

This module wraps ``miio.AirPurifierMiot`` (baseline model
``zhimi.airpurifier.mb3``) and reads the MIoT properties listed in
:data:`PROPERTY_MAP`. Construction performs **no network I/O** (A02); only
:meth:`MiDevice.read` talks to the device.

Device responses are treated as **untrusted** (S17/S25): every value is parsed
defensively with :func:`coerce_float` / :func:`coerce_int`, hostile values
become ``None`` instead of crashing, and humidity is clamped to ``[0, 100]``.
"""

from __future__ import annotations

import math
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, NamedTuple

from miio import AirPurifierMiot
from miio.exceptions import DeviceException

__all__ = [
    "AIR_PURIFIER_PROPERTY_MAP",
    "EMPTY_MODEL_SPEC",
    "MODEL_REGISTRY",
    "PET_FEEDER_PROPERTY_MAP",
    "PROPERTY_MAP",
    "DeviceError",
    "DeviceReading",
    "MiDevice",
    "ModelSpec",
    "all_metric_names",
    "coerce_float",
    "coerce_int",
    "get_model_spec",
]

# (metric, siid, piid) — the SPEC §9 property table for zhimi.airpurifier.mb3.
AIR_PURIFIER_PROPERTY_MAP: tuple[tuple[str, int, int], ...] = (
    ("temperature_celsius", 3, 8),
    ("humidity_percent", 3, 7),
    ("pm25_density_ugm3", 3, 6),
    ("filter_life_percent", 4, 3),
    ("filter_used_hours", 4, 5),
    ("motor_speed_rpm", 10, 8),
    ("aqi_state", 13, 8),
    ("power", 2, 2),
    ("mode", 2, 5),
    ("fault", 2, 1),
    ("use_time_hours", 12, 1),
)

# Backward-compatible alias: the baseline mb3 surface is exactly the air
# purifier property map (SPEC §9). New code should use the model registry.
PROPERTY_MAP: list[tuple[str, int, int]] = list(AIR_PURIFIER_PROPERTY_MAP)

# Pet-feeder family: mmgg.feeder.inland (SPEC §9 extension). These (siid, piid)
# were verified to return code=0 on the real device. ``led_control`` (9/1) and
# ``country_code`` (9/13) return error codes (2550 / -4004) and are
# intentionally NOT mapped.
PET_FEEDER_PROPERTY_MAP: tuple[tuple[str, int, int], ...] = (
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


class ModelSpec(NamedTuple):
    """The MIoT property map a single device model exposes (SPEC §9)."""

    property_map: tuple[tuple[str, int, int], ...]


# Air-purifier family: every listed model exposes the same MIoT surface.
_AIR_PURIFIER_MODELS: tuple[str, ...] = (
    "zhimi.airpurifier.mb3",
    "zhimi.airpurifier.mb3a",
    "zhimi.airpurifier.va1",
    "zhimi.airpurifier.vb2",
)

MODEL_REGISTRY: dict[str, ModelSpec] = {
    **{model: ModelSpec(property_map=AIR_PURIFIER_PROPERTY_MAP) for model in _AIR_PURIFIER_MODELS},
    "mmgg.feeder.inland": ModelSpec(property_map=PET_FEEDER_PROPERTY_MAP),
}

# An unknown model is unmapped: it exposes availability only (no property
# gauges) and performs no MIoT reads (see MiDevice.read).
EMPTY_MODEL_SPEC: ModelSpec = ModelSpec(property_map=())


def get_model_spec(model: str) -> ModelSpec:
    """Return the :class:`ModelSpec` for ``model``, else :data:`EMPTY_MODEL_SPEC`."""
    return MODEL_REGISTRY.get(model, EMPTY_MODEL_SPEC)


def all_metric_names() -> tuple[str, ...]:
    """Return the sorted union of metric names across every registered model."""
    names: set[str] = set()
    for spec in MODEL_REGISTRY.values():
        for metric, _, _ in spec.property_map:
            names.add(metric)
    return tuple(sorted(names))


_FLOAT_METRICS = {
    "temperature_celsius",
    "pm25_density_ugm3",
    "filter_life_percent",
    "filter_used_hours",
    "motor_speed_rpm",
    "use_time_hours",
}

# Humidity is a percentage; clamp readings to the valid [0, 100] range (SPEC §9).
HUMIDITY_MAX_PERCENT = 100


class DeviceError(Exception):
    """Raised when reading the device transport / properties fails."""


@dataclass(frozen=True)
class DeviceReading:
    """One parsed set of device readings (one field per SPEC §9 metric)."""

    temperature_celsius: float | None = None
    humidity_percent: float | None = None
    pm25_density_ugm3: float | None = None
    filter_life_percent: float | None = None
    filter_used_hours: float | None = None
    motor_speed_rpm: float | None = None
    aqi_state: int | None = None
    power: int | None = None
    mode: int | None = None
    fault: int | None = None
    use_time_hours: float | None = None
    # Pet-feeder family (mmgg.feeder.inland): all integer-valued (SPEC §9).
    pet_food_left_level: int | None = None
    indicator_light: int | None = None
    desiccant_left_time: int | None = None
    outfood_num: int | None = None
    outfood_id: int | None = None
    food_status: int | None = None
    outlet_status: int | None = None
    door_status: int | None = None
    key_lock: int | None = None
    clean_time: int | None = None


def coerce_float(value: Any) -> float | None:
    """Defensively convert ``value`` to a finite ``float``, else ``None``."""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        try:
            result = float(value)
        except (ValueError, OverflowError):
            return None
        return result if math.isfinite(result) else None
    if isinstance(value, str):
        try:
            result = float(value)
        except (ValueError, OverflowError):
            return None
        return result if math.isfinite(result) else None
    return None


def coerce_int(value: Any) -> int | None:
    """Defensively convert ``value`` to an integer, else ``None``."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and math.isfinite(value) and value.is_integer():
        return int(value)
    if isinstance(value, str):
        try:
            result = float(value)
        except (ValueError, OverflowError):
            return None
        if math.isfinite(result) and result.is_integer():
            return int(result)
    return None


def _lookup_value(raw: Any, siid: int, piid: int) -> Any:
    """Return the last raw item's value matching ``(siid, piid)``, else ``None``.

    A malformed item (missing or wrong siid/piid) simply never matches, so it is
    ignored without ever producing a ``None``-keyed entry (S17/S25).
    """
    result: Any = None
    if isinstance(raw, list):
        for item in raw:
            if isinstance(item, dict) and item.get("siid") == siid and item.get("piid") == piid:
                result = item.get("value")
    return result


class MiDevice:
    """Thin, I/O-free-at-construction wrapper around an ``AirPurifierMiot`` client."""

    def __init__(
        self, ip: str, token: str, model: str = "zhimi.airpurifier.mb3", timeout_s: float = 5.0
    ) -> None:
        """Wrap ``ip``/``token`` in an ``AirPurifierMiot`` client (no network I/O)."""
        self._client = AirPurifierMiot(ip, token, timeout=int(timeout_s), model=model)
        self._spec = get_model_spec(model)

    def read(self) -> DeviceReading:
        """Read the model's MIoT properties and parse them defensively.

        Raises :class:`DeviceError` if the underlying transport fails. A
        hostile or malformed response never raises — bad fields become
        ``None`` (S17/S25). An unmapped model (empty property map) returns an
        all-``None`` :class:`DeviceReading` and performs NO network I/O.
        """
        if not self._spec.property_map:
            # Unmapped model: availability-only, no property gauges, no I/O.
            return DeviceReading()
        props = [{"siid": siid, "piid": piid} for _, siid, piid in self._spec.property_map]
        try:
            get_properties: Callable[..., list[Any]] = self._client.get_properties
            raw = get_properties(props, property_getter="get_properties")
        except (DeviceException, OSError) as exc:
            raise DeviceError(f"failed to read device properties: {exc}") from exc

        kwargs: dict[str, Any] = {}
        for metric, siid, piid in self._spec.property_map:
            value = _lookup_value(raw, siid, piid)
            if metric == "humidity_percent":
                parsed = coerce_float(value)
                kwargs[metric] = (
                    parsed if parsed is not None and 0 <= parsed <= HUMIDITY_MAX_PERCENT else None
                )
            elif metric in _FLOAT_METRICS:
                kwargs[metric] = coerce_float(value)
            else:
                kwargs[metric] = coerce_int(value)

        return DeviceReading(**kwargs)
