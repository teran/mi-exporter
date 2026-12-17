"""Environment-driven configuration (SPEC §5 / §8 / §9, SEC01/SEC02/S17).

The configuration is read from the environment and validated at load time so
the process fails fast on a misconfigured deployment. The device token is
treated as a secret: it is annotated ``secret:true`` and is never included in
``repr`` or any log output (SEC02).
"""

from __future__ import annotations

import ipaddress
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field

__all__ = ["Config", "ConfigError", "load_config"]

TOKEN_RE = re.compile(r"^[0-9a-fA-F]{32}$")


class ConfigError(Exception):
    """Raised when the environment does not describe a valid configuration."""


@dataclass(frozen=True)
class Config:
    """Validated runtime configuration."""

    listen_addr: str = ":8080"
    internal_addr: str = ":8081"
    xiaomi_ip: str = ""
    xiaomi_token: str = field(default="", metadata={"secret": True})
    poll_interval_s: int = 30
    log_level: str = "info"
    log_format: str = "text"

    @property
    def token_masked(self) -> str:
        """A short, non-reversible representation of the device token."""
        if not self.xiaomi_token:
            return ""
        return f"{self.xiaomi_token[:6]}…"

    def __repr__(self) -> str:
        return (
            f"Config(listen_addr={self.listen_addr!r}, "
            f"internal_addr={self.internal_addr!r}, "
            f"xiaomi_ip={self.xiaomi_ip!r}, "
            f"xiaomi_token={self.token_masked!r}, "
            f"poll_interval_s={self.poll_interval_s!r}, "
            f"log_level={self.log_level!r}, "
            f"log_format={self.log_format!r})"
        )


def load_config(env: Mapping[str, str] | None = None) -> Config:
    """Build and validate a :class:`Config` from the environment.

    ``env`` defaults to ``os.environ``. Raises :class:`ConfigError` on any
    missing, empty or invalid required value.
    """
    if env is None:
        env = os.environ

    xiaomi_ip = env.get("XIAOMI_IP", "")
    xiaomi_token = env.get("XIAOMI_TOKEN", "")

    if not xiaomi_ip:
        raise ConfigError("XIAOMI_IP is required")
    if not xiaomi_token:
        raise ConfigError("XIAOMI_TOKEN is required")

    try:
        ipaddress.ip_address(xiaomi_ip)
    except ValueError:
        raise ConfigError(f"invalid XIAOMI_IP: {xiaomi_ip!r}") from None

    if not TOKEN_RE.fullmatch(xiaomi_token):
        raise ConfigError("XIAOMI_TOKEN must be exactly 32 hexadecimal characters")

    poll_interval_raw = env.get("POLL_INTERVAL_S", "30")
    try:
        poll_interval_s = int(poll_interval_raw)
    except (TypeError, ValueError):
        raise ConfigError(f"invalid POLL_INTERVAL_S: {poll_interval_raw!r}") from None
    if poll_interval_s <= 0:
        raise ConfigError("POLL_INTERVAL_S must be a positive integer")

    log_format = env.get("LOG_FORMAT", "text")
    if log_format not in ("text", "json"):
        raise ConfigError(f"invalid LOG_FORMAT: {log_format!r}")

    return Config(
        listen_addr=env.get("LISTEN_ADDR", ":8080"),
        internal_addr=env.get("INTERNAL_ADDR", ":8081"),
        xiaomi_ip=xiaomi_ip,
        xiaomi_token=xiaomi_token,
        poll_interval_s=poll_interval_s,
        log_level=env.get("LOG_LEVEL", "info"),
        log_format=log_format,
    )
