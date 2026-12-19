"""Unit tests for ``mi_exporter.config`` (SPEC §5 / §8 / §9, SEC01/SEC02/S17).

Covers the env-driven configuration contract:

- Defaults for ``LISTEN_ADDR=:8080``, ``INTERNAL_ADDR=:8081``,
  ``POLL_INTERVAL_S=30``, ``LOG_LEVEL=info``, ``LOG_FORMAT=text``.
- Multi-device ``XIAOMI_DEVICES`` (JSON array of {ip, token, model?, interval?,
  name?}) with fail-fast validation (S17): >=1 device, valid IP, 32-hex token,
  no duplicate IPs, invalid JSON -> error.
- Legacy ``XIAOMI_IP``/``XIAOMI_TOKEN`` single-device fallback; BOTH set ->
  error.
- Tokens are secrets: redacted in ``repr`` (SEC02), ``DeviceSpec.token_masked``.
- ``DeviceSpec.label`` == name, else ip.
- No ``LOG_FILENAME`` / ``ALLOW_DIRS`` (L03/S04).

Tests are hermetic: configuration is injected as a plain mapping (or via
``monkeypatch`` on ``os.environ``) — no filesystem, no network.
"""

from __future__ import annotations

import json
from dataclasses import FrozenInstanceError

import pytest
from hypothesis import given
from hypothesis import strategies as st

from mi_exporter.config import Config, ConfigError, DeviceSpec, load_config

HEX = "0123456789abcdef"
HEX_UPPER = "0123456789ABCDEF"

VALID_IP = "192.168.1.42"
VALID_TOKEN = "ab" * 16  # 32 hex chars

DEFAULT_POLL_INTERVAL_S = 30
OVERRIDE_POLL_INTERVAL_S = 15
DEVICE_INTERVAL_S = 7
TOKEN_MASK_MAX_LEN = 12


def devices_json(*devices) -> str:
    """Serialize the given device dicts into an ``XIAOMI_DEVICES`` JSON string."""
    return json.dumps(list(devices))


def base_env(**overrides) -> dict[str, str]:
    """Return a minimal valid environment dict with the given overrides applied."""
    env = {
        "XIAOMI_DEVICES": devices_json({"ip": VALID_IP, "token": VALID_TOKEN}),
    }
    env.update(overrides)
    return env


def legacy_env(**overrides) -> dict[str, str]:
    """Return a legacy single-device environment dict with the given overrides."""
    env = {"XIAOMI_IP": VALID_IP, "XIAOMI_TOKEN": VALID_TOKEN}
    env.update(overrides)
    return env


# --------------------------------------------------------------------------
# Defaults (SPEC §5/O04/L04)
# --------------------------------------------------------------------------
class TestDefaults:
    """Defaults are applied when only the required config is set (SPEC §5)."""

    @staticmethod
    def test_defaults_applied_when_only_required_set():
        """Defaults are applied when only the required config is set."""
        cfg = load_config(base_env())
        assert isinstance(cfg, Config)
        assert cfg.listen_addr == ":8080"
        assert cfg.internal_addr == ":8081"
        assert cfg.poll_interval_s == DEFAULT_POLL_INTERVAL_S
        assert cfg.log_level == "info"
        assert cfg.log_format == "text"
        assert len(cfg.devices) == 1
        assert cfg.devices[0].ip == VALID_IP
        assert cfg.devices[0].model == "zhimi.airpurifier.mb3"

    @staticmethod
    def test_defaults_via_monkeypatched_environ(monkeypatch):
        """Defaults are applied when config is read from ``os.environ``."""
        monkeypatch.setenv("XIAOMI_DEVICES", devices_json({"ip": VALID_IP, "token": VALID_TOKEN}))
        cfg = load_config()
        assert cfg.listen_addr == ":8080"
        assert cfg.internal_addr == ":8081"
        assert cfg.poll_interval_s == DEFAULT_POLL_INTERVAL_S

    @staticmethod
    def test_explicit_overrides_respected():
        """Explicit overrides replace the defaults."""
        cfg = load_config(
            base_env(
                LISTEN_ADDR=":9000",
                INTERNAL_ADDR=":9001",
                POLL_INTERVAL_S="15",
                LOG_LEVEL="debug",
                LOG_FORMAT="json",
            )
        )
        assert cfg.listen_addr == ":9000"
        assert cfg.internal_addr == ":9001"
        assert cfg.poll_interval_s == OVERRIDE_POLL_INTERVAL_S
        assert cfg.log_level == "debug"
        assert cfg.log_format == "json"


# --------------------------------------------------------------------------
# DeviceSpec validation (A05/S17)
# --------------------------------------------------------------------------
class TestDeviceSpecValidation:
    """DeviceSpec fields are parsed and validated fail-fast (A05/S17)."""

    @staticmethod
    def test_multiple_devices_accepted():
        """Multiple devices in ``XIAOMI_DEVICES`` are all parsed."""
        cfg = load_config(
            base_env(
                XIAOMI_DEVICES=devices_json(
                    {"ip": "10.0.0.1", "token": "a" * 32, "name": "living"},
                    {"ip": "10.0.0.2", "token": "b" * 32},
                )
            )
        )
        assert [d.ip for d in cfg.devices] == ["10.0.0.1", "10.0.0.2"]
        assert cfg.devices[0].name == "living"

    @staticmethod
    def test_per_device_model_and_interval_parsed():
        """Per-device model and interval are parsed into the spec."""
        cfg = load_config(
            base_env(
                XIAOMI_DEVICES=devices_json(
                    {
                        "ip": "10.0.0.1",
                        "token": "a" * 32,
                        "model": "zhimi.airpurifier.mb2",
                        "interval": 7,
                    }
                )
            )
        )
        spec = cfg.devices[0]
        assert spec.model == "zhimi.airpurifier.mb2"
        assert spec.poll_interval_s == DEVICE_INTERVAL_S

    @staticmethod
    def test_interval_optional_defaults_none():
        """An omitted per-device interval defaults to ``None``."""
        cfg = load_config(base_env())
        assert cfg.devices[0].poll_interval_s is None

    @pytest.mark.parametrize(
        "bad",
        [
            "not-an-ip",
            "192.168.1",
            "192.168.1.999",
            "example.com",
            "localhost",
            "",
        ],
    )
    @staticmethod
    def test_bad_device_ip_rejected(bad):
        """An invalid device IP is rejected."""
        with pytest.raises(ConfigError):
            load_config(base_env(XIAOMI_DEVICES=devices_json({"ip": bad, "token": VALID_TOKEN})))

    @pytest.mark.parametrize(
        "bad",
        ["abc", "a" * 33, "g" * 32, "z" * 32, "a" * 31, ""],
    )
    @staticmethod
    def test_bad_device_token_rejected(bad):
        """An invalid device token is rejected."""
        with pytest.raises(ConfigError):
            load_config(base_env(XIAOMI_DEVICES=devices_json({"ip": VALID_IP, "token": bad})))

    @staticmethod
    def test_missing_ip_rejected():
        """A device without an IP is rejected."""
        with pytest.raises(ConfigError):
            load_config(base_env(XIAOMI_DEVICES=devices_json({"token": VALID_TOKEN})))

    @staticmethod
    def test_missing_token_rejected():
        """A device without a token is rejected."""
        with pytest.raises(ConfigError):
            load_config(base_env(XIAOMI_DEVICES=devices_json({"ip": VALID_IP})))

    @staticmethod
    def test_non_object_item_rejected():
        """A non-object list item is rejected."""
        with pytest.raises(ConfigError):
            load_config(base_env(XIAOMI_DEVICES='["nope"]'))

    @staticmethod
    def test_bad_model_rejected():
        """A non-string model is rejected."""
        with pytest.raises(ConfigError):
            load_config(
                base_env(
                    XIAOMI_DEVICES=devices_json({"ip": VALID_IP, "token": VALID_TOKEN, "model": ""})
                )
            )

    @staticmethod
    def test_bad_name_rejected():
        """A non-string name is rejected."""
        with pytest.raises(ConfigError):
            load_config(
                base_env(
                    XIAOMI_DEVICES=devices_json({"ip": VALID_IP, "token": VALID_TOKEN, "name": 7})
                )
            )

    @staticmethod
    def test_non_integer_interval_rejected():
        """A non-integer interval is rejected."""
        with pytest.raises(ConfigError):
            load_config(
                base_env(
                    XIAOMI_DEVICES=devices_json(
                        {"ip": VALID_IP, "token": VALID_TOKEN, "interval": "soon"}
                    )
                )
            )

    @staticmethod
    def test_non_positive_interval_rejected():
        """A non-positive interval is rejected."""
        for bad in ("0", "-5"):
            with pytest.raises(ConfigError):
                load_config(
                    base_env(
                        XIAOMI_DEVICES=devices_json(
                            {"ip": VALID_IP, "token": VALID_TOKEN, "interval": bad}
                        )
                    )
                )

    @staticmethod
    def test_duplicate_ip_rejected():
        """Duplicate device IPs are rejected."""
        with pytest.raises(ConfigError):
            load_config(
                base_env(
                    XIAOMI_DEVICES=devices_json(
                        {"ip": VALID_IP, "token": "a" * 32},
                        {"ip": VALID_IP, "token": "b" * 32},
                    )
                )
            )

    @staticmethod
    def test_empty_list_rejected():
        """An empty device list is rejected."""
        with pytest.raises(ConfigError):
            load_config(base_env(XIAOMI_DEVICES="[]"))

    @staticmethod
    def test_invalid_json_rejected():
        """Invalid JSON in ``XIAOMI_DEVICES`` is rejected."""
        with pytest.raises(ConfigError):
            load_config(base_env(XIAOMI_DEVICES="{not json"))

    @staticmethod
    def test_non_array_json_rejected():
        """A non-array JSON value is rejected."""
        with pytest.raises(ConfigError):
            load_config(base_env(XIAOMI_DEVICES='"just a string"'))

    @staticmethod
    def test_ipv6_device_accepted():
        """An IPv6 device address is accepted."""
        cfg = load_config(
            base_env(XIAOMI_DEVICES=devices_json({"ip": "::1", "token": VALID_TOKEN}))
        )
        assert cfg.devices[0].ip == "::1"

    @staticmethod
    def test_uppercase_hex_token_accepted():
        """An uppercase hex token is accepted."""
        cfg = load_config(
            base_env(XIAOMI_DEVICES=devices_json({"ip": VALID_IP, "token": "A" * 32}))
        )
        assert cfg.devices[0].token == "A" * 32

    @staticmethod
    def test_unknown_model_string_accepted():
        """An unknown model string is accepted (not fail-fast)."""
        # Unknown models are NOT fail-fast: model is a plain non-empty string
        # that the device layer maps to an empty spec at runtime (device/config
        # are independent per .importlinter).
        cfg = load_config(
            base_env(
                XIAOMI_DEVICES=devices_json(
                    {"ip": VALID_IP, "token": VALID_TOKEN, "model": "chihuahua.petfeeder.v1"}
                )
            )
        )
        assert cfg.devices[0].model == "chihuahua.petfeeder.v1"


# --------------------------------------------------------------------------
# Legacy fallback + both-set error
# --------------------------------------------------------------------------
class TestLegacyFallback:
    """Legacy single-device fallback and the both-set error."""

    @staticmethod
    def test_legacy_ip_token_accepted():
        """Legacy ``XIAOMI_IP``/``XIAOMI_TOKEN`` are accepted."""
        cfg = load_config(legacy_env())
        assert len(cfg.devices) == 1
        assert cfg.devices[0].ip == VALID_IP
        assert cfg.devices[0].token == VALID_TOKEN

    @staticmethod
    def test_legacy_missing_ip_raises():
        """A missing legacy IP raises."""
        env = legacy_env()
        del env["XIAOMI_IP"]
        with pytest.raises(ConfigError):
            load_config(env)

    @staticmethod
    def test_legacy_empty_ip_raises():
        """An empty legacy IP raises."""
        with pytest.raises(ConfigError):
            load_config(legacy_env(XIAOMI_IP=""))

    @staticmethod
    def test_legacy_missing_token_raises():
        """A missing legacy token raises."""
        env = legacy_env()
        del env["XIAOMI_TOKEN"]
        with pytest.raises(ConfigError):
            load_config(env)

    @staticmethod
    def test_legacy_empty_token_raises():
        """An empty legacy token raises."""
        with pytest.raises(ConfigError):
            load_config(legacy_env(XIAOMI_TOKEN=""))

    @staticmethod
    def test_legacy_bad_ip_rejected():
        """An invalid legacy IP is rejected."""
        with pytest.raises(ConfigError):
            load_config(legacy_env(XIAOMI_IP="not-an-ip"))

    @staticmethod
    def test_legacy_bad_token_rejected():
        """An invalid legacy token is rejected."""
        with pytest.raises(ConfigError):
            load_config(legacy_env(XIAOMI_TOKEN="xyz"))

    @staticmethod
    def test_both_set_raises():
        """Setting both legacy and multi-device config raises."""
        with pytest.raises(ConfigError):
            load_config(base_env(XIAOMI_IP=VALID_IP, XIAOMI_TOKEN=VALID_TOKEN))

    @staticmethod
    def test_devices_empty_uses_legacy():
        """An empty ``XIAOMI_DEVICES`` falls back to the legacy path."""
        # XIAOMI_DEVICES="" is treated as unset -> legacy path.
        cfg = load_config(legacy_env(XIAOMI_DEVICES=""))
        assert cfg.devices[0].ip == VALID_IP


# --------------------------------------------------------------------------
# Token redaction (SEC02) + DeviceSpec.label
# --------------------------------------------------------------------------
class TestRedactionAndLabel:
    """Token redaction (SEC02) and ``DeviceSpec.label`` resolution."""

    @staticmethod
    def test_repr_redacts_token():
        """The config repr never contains the raw token."""
        cfg = load_config(base_env())
        assert VALID_TOKEN not in repr(cfg)
        assert "abababababababababababababababab" not in repr(cfg)

    @staticmethod
    def test_devicespec_repr_omits_token():
        """The ``DeviceSpec`` repr omits the raw token."""
        spec = DeviceSpec(ip="1.1.1.1", token="c" * 32)
        assert "c" * 32 not in repr(spec)

    @staticmethod
    def test_token_masked_never_equals_raw():
        """``token_masked`` never equals the raw token and is bounded in length."""
        spec = DeviceSpec(ip="1.1.1.1", token=VALID_TOKEN)
        assert spec.token_masked != VALID_TOKEN
        assert len(spec.token_masked) <= TOKEN_MASK_MAX_LEN

    @staticmethod
    def test_token_masked_empty():
        """An empty token yields an empty masked token."""
        assert not DeviceSpec(ip="1.1.1.1", token="").token_masked

    @staticmethod
    def test_label_defaults_to_ip():
        """``label`` defaults to the device IP."""
        assert DeviceSpec(ip="1.1.1.1", token="a" * 32).label == "1.1.1.1"

    @staticmethod
    def test_label_prefers_name():
        """``label`` prefers ``name`` over the IP."""
        assert DeviceSpec(ip="1.1.1.1", token="a" * 32, name="living").label == "living"


# --------------------------------------------------------------------------
# LOG_FORMAT / POLL_INTERVAL validation (unchanged)
# --------------------------------------------------------------------------
class TestRemainingValidation:
    """Remaining LOG_FORMAT / POLL_INTERVAL validation."""

    @staticmethod
    def test_bad_log_format_rejected():
        """An unknown log format is rejected."""
        with pytest.raises(ConfigError):
            load_config(base_env(LOG_FORMAT="xml"))

    @staticmethod
    def test_non_integer_poll_interval_rejected():
        """A non-integer poll interval is rejected."""
        with pytest.raises(ConfigError):
            load_config(base_env(POLL_INTERVAL_S="soon"))

    @staticmethod
    def test_non_positive_poll_interval_rejected():
        """A non-positive poll interval is rejected."""
        for bad in ("0", "-5"):
            with pytest.raises(ConfigError):
                load_config(base_env(POLL_INTERVAL_S=bad))

    @staticmethod
    def test_poll_interval_is_int():
        """The poll interval is parsed as an int."""
        cfg = load_config(base_env(POLL_INTERVAL_S="7"))
        assert cfg.poll_interval_s == DEVICE_INTERVAL_S
        assert isinstance(cfg.poll_interval_s, int)


# --------------------------------------------------------------------------
# Contract: no LOG_FILENAME / no ALLOW_DIRS (L03/S04)
# --------------------------------------------------------------------------
class TestNoFilesystemConfig:
    """The config exposes no filesystem-related fields (L03/S04)."""

    @staticmethod
    def test_no_log_filename_field():
        """The config has no ``log_filename`` field."""
        assert not hasattr(load_config(base_env()), "log_filename")

    @staticmethod
    def test_no_allow_dirs_field():
        """The config has no ``allow_dirs`` field."""
        assert not hasattr(load_config(base_env()), "allow_dirs")

    @staticmethod
    def test_ignores_log_filename_env():
        """The ``LOG_FILENAME`` env var is ignored."""
        cfg = load_config(base_env(LOG_FILENAME="/var/log/app.log"))
        assert not hasattr(cfg, "log_filename")


# --------------------------------------------------------------------------
# Hypothesis property tests
# --------------------------------------------------------------------------
class TestHypothesis:
    """Property tests over token and interval inputs."""

    @staticmethod
    @given(st.text(alphabet=HEX, min_size=32, max_size=32))
    def test_any_32_hex_token_is_accepted(token):
        """Any 32-hex-char token is accepted and masked."""
        spec = DeviceSpec(ip="1.1.1.1", token=token)
        assert spec.token == token
        assert spec.token_masked == f"{token[:6]}…"

    @staticmethod
    @given(st.text(alphabet="ghzXYZ-_ ", min_size=1, max_size=40))
    def test_non_hex_token_is_rejected(token):
        """A non-hex token is rejected."""
        with pytest.raises(ConfigError):
            load_config(base_env(XIAOMI_DEVICES=devices_json({"ip": VALID_IP, "token": token})))

    @staticmethod
    @given(st.integers(min_value=1, max_value=86400))
    def test_any_positive_interval_is_accepted(interval):
        """Any positive poll interval is accepted."""
        cfg = load_config(base_env(POLL_INTERVAL_S=str(interval)))
        assert cfg.poll_interval_s == interval


class TestConfigIsFrozen:
    """Config and DeviceSpec are immutable dataclasses."""

    @staticmethod
    def test_config_is_immutable():
        """Assigning to a ``Config`` field raises."""
        cfg = load_config(base_env())
        with pytest.raises(FrozenInstanceError):
            cfg.listen_addr = ":9999"  # type: ignore[misc]

    @staticmethod
    def test_devicespec_is_immutable():
        """Assigning to a ``DeviceSpec`` field raises."""
        spec = DeviceSpec(ip="1.1.1.1", token=VALID_TOKEN)
        with pytest.raises(FrozenInstanceError):
            spec.ip = "2.2.2.2"  # type: ignore[misc]
