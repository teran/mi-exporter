"""Environment-driven configuration (SPEC §5 / §8 / §9, SEC01/SEC02/S17).

The configuration is read from the environment and validated at load time so
the process fails fast on a misconfigured deployment. Multi-device support
configures one or more devices via ``XIAOMI_DEVICES`` (a JSON array); the
legacy ``XIAOMI_IP``/``XIAOMI_TOKEN`` pair remains as a single-device fallback.
Device tokens are treated as secrets: they are annotated ``secret:true`` and
never appear in ``repr`` or any log output (SEC02).
"""

from __future__ import annotations

import ipaddress
import json
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field

__all__ = ["Config", "ConfigError", "DeviceSpec", "load_config"]

TOKEN_RE = re.compile(r"^[0-9a-fA-F]{32}$")

DEFAULT_MODEL = "zhimi.airpurifier.mb3"

EMPTY_STR = ""


class ConfigError(Exception):
    """Raised when the environment does not describe a valid configuration."""


@dataclass(frozen=True)
class DeviceSpec:
    """A validated, immutable description of one device to poll (A05)."""

    ip: str
    token: str = field(repr=False, metadata={"secret": True})
    model: str = DEFAULT_MODEL
    poll_interval_s: int | None = None
    name: str = ""

    @property
    def token_masked(self) -> str:
        """A short, non-reversible representation of the device token (SEC02)."""
        if not self.token:
            return ""
        return f"{self.token[:6]}…"

    @property
    def label(self) -> str:
        """The Prometheus ``device`` label value: the name, else the IP."""
        return self.name or self.ip


@dataclass(frozen=True)
class Config:
    """Validated runtime configuration."""

    listen_addr: str = ":8080"
    internal_addr: str = ":8081"
    devices: tuple[DeviceSpec, ...] = ()
    poll_interval_s: int = 30
    log_level: str = "info"
    log_format: str = "text"


def _validate_device_ip(ip: str) -> None:
    try:
        ipaddress.ip_address(ip)
    except ValueError:
        raise ConfigError(f"invalid device IP: {ip!r}") from None


def _validate_token(token: str) -> None:
    if not TOKEN_RE.fullmatch(token):
        raise ConfigError("device token must be exactly 32 hexadecimal characters")


def _parse_device_spec(item: object, index: int) -> DeviceSpec:
    if not isinstance(item, dict):
        raise ConfigError(f"XIAOMI_DEVICES item {index} must be an object")

    ip = item.get("ip")
    token = item.get("token")
    if not isinstance(ip, str) or not ip:
        raise ConfigError(f"XIAOMI_DEVICES item {index}: 'ip' is required")
    if not isinstance(token, str) or not token:
        raise ConfigError(f"XIAOMI_DEVICES item {index}: 'token' is required")
    _validate_device_ip(ip)
    _validate_token(token)

    model = item.get("model", DEFAULT_MODEL)
    if not isinstance(model, str) or not model:
        raise ConfigError(f"XIAOMI_DEVICES item {index}: 'model' must be a non-empty string")

    name = item.get("name", "")
    if not isinstance(name, str):
        raise ConfigError(f"XIAOMI_DEVICES item {index}: 'name' must be a string")

    poll_interval_s: int | None = None
    raw_interval = item.get("interval")
    if raw_interval is not None:
        try:
            poll_interval_s = int(raw_interval)
        except (TypeError, ValueError):
            raise ConfigError(
                f"XIAOMI_DEVICES item {index}: 'interval' must be a positive integer"
            ) from None
        if poll_interval_s <= 0:
            raise ConfigError(f"XIAOMI_DEVICES item {index}: 'interval' must be a positive integer")

    return DeviceSpec(
        ip=ip,
        token=token,
        model=model,
        poll_interval_s=poll_interval_s,
        name=name,
    )


def _parse_devices(raw: str) -> tuple[DeviceSpec, ...]:
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        raise ConfigError("XIAOMI_DEVICES is not valid JSON") from None
    if not isinstance(data, list):
        raise ConfigError("XIAOMI_DEVICES must be a JSON array")
    if not data:
        raise ConfigError("XIAOMI_DEVICES must contain at least one device")

    specs = tuple(_parse_device_spec(item, i) for i, item in enumerate(data))
    seen: set[str] = set()
    for spec in specs:
        if spec.ip in seen:
            raise ConfigError(f"duplicate device IP: {spec.ip!r}")
        seen.add(spec.ip)
    return specs


def _parse_legacy(ip: str, token: str) -> tuple[DeviceSpec, ...]:
    if not ip:
        raise ConfigError("XIAOMI_IP is required when XIAOMI_DEVICES is unset")
    if not token:
        raise ConfigError("XIAOMI_TOKEN is required when XIAOMI_DEVICES is unset")
    _validate_device_ip(ip)
    _validate_token(token)
    return (DeviceSpec(ip=ip, token=token),)


def load_config(env: Mapping[str, str] | None = None) -> Config:
    """Build and validate a :class:`Config` from the environment.

    ``env`` defaults to ``os.environ``. Raises :class:`ConfigError` on any
    missing, empty or invalid required value.
    """
    if env is None:
        env = os.environ

    devices_raw = env.get("XIAOMI_DEVICES", "").strip()
    has_devices = bool(devices_raw)
    legacy_ip = env.get("XIAOMI_IP", "")
    legacy_token = env.get("XIAOMI_TOKEN", "")
    has_legacy = (legacy_ip != EMPTY_STR) or (legacy_token != EMPTY_STR)

    if has_devices and has_legacy:
        raise ConfigError("XIAOMI_DEVICES cannot be combined with XIAOMI_IP/XIAOMI_TOKEN")

    devices = _parse_devices(devices_raw) if has_devices else _parse_legacy(legacy_ip, legacy_token)

    poll_interval_raw = env.get("POLL_INTERVAL_S", "30")
    try:
        poll_interval_s = int(poll_interval_raw)
    except (TypeError, ValueError):
        raise ConfigError(f"invalid POLL_INTERVAL_S: {poll_interval_raw!r}") from None
    if poll_interval_s <= 0:
        raise ConfigError("POLL_INTERVAL_S must be a positive integer")

    log_format = env.get("LOG_FORMAT", "text")
    if log_format not in {"text", "json"}:
        raise ConfigError(f"invalid LOG_FORMAT: {log_format!r}")

    return Config(
        listen_addr=env.get("LISTEN_ADDR", ":8080"),
        internal_addr=env.get("INTERNAL_ADDR", ":8081"),
        devices=devices,
        poll_interval_s=poll_interval_s,
        log_level=env.get("LOG_LEVEL", "info"),
        log_format=log_format,
    )
