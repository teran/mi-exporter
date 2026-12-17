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

import pytest
from hypothesis import given
from hypothesis import strategies as st

from mi_exporter.config import Config, ConfigError, DeviceSpec, load_config

HEX = "0123456789abcdef"
HEX_UPPER = "0123456789ABCDEF"

VALID_IP = "192.168.1.42"
VALID_TOKEN = "ab" * 16  # 32 hex chars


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
    def test_defaults_applied_when_only_required_set(self):
        cfg = load_config(base_env())
        assert isinstance(cfg, Config)
        assert cfg.listen_addr == ":8080"
        assert cfg.internal_addr == ":8081"
        assert cfg.poll_interval_s == 30
        assert cfg.log_level == "info"
        assert cfg.log_format == "text"
        assert len(cfg.devices) == 1
        assert cfg.devices[0].ip == VALID_IP
        assert cfg.devices[0].model == "zhimi.airpurifier.mb3"

    def test_defaults_via_monkeypatched_environ(self, monkeypatch):
        monkeypatch.setenv("XIAOMI_DEVICES", devices_json({"ip": VALID_IP, "token": VALID_TOKEN}))
        cfg = load_config()
        assert cfg.listen_addr == ":8080"
        assert cfg.internal_addr == ":8081"
        assert cfg.poll_interval_s == 30

    def test_explicit_overrides_respected(self):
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
        assert cfg.poll_interval_s == 15
        assert cfg.log_level == "debug"
        assert cfg.log_format == "json"


# --------------------------------------------------------------------------
# DeviceSpec validation (A05/S17)
# --------------------------------------------------------------------------
class TestDeviceSpecValidation:
    def test_multiple_devices_accepted(self):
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

    def test_per_device_model_and_interval_parsed(self):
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
        assert spec.poll_interval_s == 7

    def test_interval_optional_defaults_none(self):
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
    def test_bad_device_ip_rejected(self, bad):
        with pytest.raises(ConfigError):
            load_config(base_env(XIAOMI_DEVICES=devices_json({"ip": bad, "token": VALID_TOKEN})))

    @pytest.mark.parametrize(
        "bad",
        ["abc", "a" * 33, "g" * 32, "z" * 32, "a" * 31, ""],
    )
    def test_bad_device_token_rejected(self, bad):
        with pytest.raises(ConfigError):
            load_config(base_env(XIAOMI_DEVICES=devices_json({"ip": VALID_IP, "token": bad})))

    def test_missing_ip_rejected(self):
        with pytest.raises(ConfigError):
            load_config(base_env(XIAOMI_DEVICES=devices_json({"token": VALID_TOKEN})))

    def test_missing_token_rejected(self):
        with pytest.raises(ConfigError):
            load_config(base_env(XIAOMI_DEVICES=devices_json({"ip": VALID_IP})))

    def test_non_object_item_rejected(self):
        with pytest.raises(ConfigError):
            load_config(base_env(XIAOMI_DEVICES='["nope"]'))

    def test_bad_model_rejected(self):
        with pytest.raises(ConfigError):
            load_config(
                base_env(
                    XIAOMI_DEVICES=devices_json({"ip": VALID_IP, "token": VALID_TOKEN, "model": ""})
                )
            )

    def test_bad_name_rejected(self):
        with pytest.raises(ConfigError):
            load_config(
                base_env(
                    XIAOMI_DEVICES=devices_json({"ip": VALID_IP, "token": VALID_TOKEN, "name": 7})
                )
            )

    def test_non_integer_interval_rejected(self):
        with pytest.raises(ConfigError):
            load_config(
                base_env(
                    XIAOMI_DEVICES=devices_json(
                        {"ip": VALID_IP, "token": VALID_TOKEN, "interval": "soon"}
                    )
                )
            )

    def test_non_positive_interval_rejected(self):
        for bad in ("0", "-5"):
            with pytest.raises(ConfigError):
                load_config(
                    base_env(
                        XIAOMI_DEVICES=devices_json(
                            {"ip": VALID_IP, "token": VALID_TOKEN, "interval": bad}
                        )
                    )
                )

    def test_duplicate_ip_rejected(self):
        with pytest.raises(ConfigError):
            load_config(
                base_env(
                    XIAOMI_DEVICES=devices_json(
                        {"ip": VALID_IP, "token": "a" * 32},
                        {"ip": VALID_IP, "token": "b" * 32},
                    )
                )
            )

    def test_empty_list_rejected(self):
        with pytest.raises(ConfigError):
            load_config(base_env(XIAOMI_DEVICES="[]"))

    def test_invalid_json_rejected(self):
        with pytest.raises(ConfigError):
            load_config(base_env(XIAOMI_DEVICES="{not json"))

    def test_non_array_json_rejected(self):
        with pytest.raises(ConfigError):
            load_config(base_env(XIAOMI_DEVICES='"just a string"'))

    def test_ipv6_device_accepted(self):
        cfg = load_config(
            base_env(XIAOMI_DEVICES=devices_json({"ip": "::1", "token": VALID_TOKEN}))
        )
        assert cfg.devices[0].ip == "::1"

    def test_uppercase_hex_token_accepted(self):
        cfg = load_config(
            base_env(XIAOMI_DEVICES=devices_json({"ip": VALID_IP, "token": "A" * 32}))
        )
        assert cfg.devices[0].token == "A" * 32

    def test_unknown_model_string_accepted(self):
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
    def test_legacy_ip_token_accepted(self):
        cfg = load_config(legacy_env())
        assert len(cfg.devices) == 1
        assert cfg.devices[0].ip == VALID_IP
        assert cfg.devices[0].token == VALID_TOKEN

    def test_legacy_missing_ip_raises(self):
        env = legacy_env()
        del env["XIAOMI_IP"]
        with pytest.raises(ConfigError):
            load_config(env)

    def test_legacy_empty_ip_raises(self):
        with pytest.raises(ConfigError):
            load_config(legacy_env(XIAOMI_IP=""))

    def test_legacy_missing_token_raises(self):
        env = legacy_env()
        del env["XIAOMI_TOKEN"]
        with pytest.raises(ConfigError):
            load_config(env)

    def test_legacy_empty_token_raises(self):
        with pytest.raises(ConfigError):
            load_config(legacy_env(XIAOMI_TOKEN=""))

    def test_legacy_bad_ip_rejected(self):
        with pytest.raises(ConfigError):
            load_config(legacy_env(XIAOMI_IP="not-an-ip"))

    def test_legacy_bad_token_rejected(self):
        with pytest.raises(ConfigError):
            load_config(legacy_env(XIAOMI_TOKEN="xyz"))

    def test_both_set_raises(self):
        with pytest.raises(ConfigError):
            load_config(base_env(XIAOMI_IP=VALID_IP, XIAOMI_TOKEN=VALID_TOKEN))

    def test_devices_empty_uses_legacy(self):
        # XIAOMI_DEVICES="" is treated as unset -> legacy path.
        cfg = load_config(legacy_env(XIAOMI_DEVICES=""))
        assert cfg.devices[0].ip == VALID_IP


# --------------------------------------------------------------------------
# Token redaction (SEC02) + DeviceSpec.label
# --------------------------------------------------------------------------
class TestRedactionAndLabel:
    def test_repr_redacts_token(self):
        cfg = load_config(base_env())
        assert VALID_TOKEN not in repr(cfg)
        assert "abababababababababababababababab" not in repr(cfg)

    def test_devicespec_repr_omits_token(self):
        spec = DeviceSpec(ip="1.1.1.1", token="c" * 32)
        assert "c" * 32 not in repr(spec)

    def test_token_masked_never_equals_raw(self):
        spec = DeviceSpec(ip="1.1.1.1", token=VALID_TOKEN)
        assert spec.token_masked != VALID_TOKEN
        assert len(spec.token_masked) <= 12

    def test_token_masked_empty(self):
        assert DeviceSpec(ip="1.1.1.1", token="").token_masked == ""

    def test_label_defaults_to_ip(self):
        assert DeviceSpec(ip="1.1.1.1", token="a" * 32).label == "1.1.1.1"

    def test_label_prefers_name(self):
        assert DeviceSpec(ip="1.1.1.1", token="a" * 32, name="living").label == "living"


# --------------------------------------------------------------------------
# LOG_FORMAT / POLL_INTERVAL validation (unchanged)
# --------------------------------------------------------------------------
class TestRemainingValidation:
    def test_bad_log_format_rejected(self):
        with pytest.raises(ConfigError):
            load_config(base_env(LOG_FORMAT="xml"))

    def test_non_integer_poll_interval_rejected(self):
        with pytest.raises(ConfigError):
            load_config(base_env(POLL_INTERVAL_S="soon"))

    def test_non_positive_poll_interval_rejected(self):
        for bad in ("0", "-5"):
            with pytest.raises(ConfigError):
                load_config(base_env(POLL_INTERVAL_S=bad))

    def test_poll_interval_is_int(self):
        cfg = load_config(base_env(POLL_INTERVAL_S="7"))
        assert cfg.poll_interval_s == 7
        assert isinstance(cfg.poll_interval_s, int)


# --------------------------------------------------------------------------
# Contract: no LOG_FILENAME / no ALLOW_DIRS (L03/S04)
# --------------------------------------------------------------------------
class TestNoFilesystemConfig:
    def test_no_log_filename_field(self):
        assert not hasattr(load_config(base_env()), "log_filename")

    def test_no_allow_dirs_field(self):
        assert not hasattr(load_config(base_env()), "allow_dirs")

    def test_ignores_log_filename_env(self):
        cfg = load_config(base_env(LOG_FILENAME="/var/log/app.log"))
        assert not hasattr(cfg, "log_filename")


# --------------------------------------------------------------------------
# Hypothesis property tests
# --------------------------------------------------------------------------
class TestHypothesis:
    @given(st.text(alphabet=HEX, min_size=32, max_size=32))
    def test_any_32_hex_token_is_accepted(self, token):
        spec = DeviceSpec(ip="1.1.1.1", token=token)
        assert spec.token == token
        assert spec.token_masked == f"{token[:6]}…"

    @given(st.text(alphabet="ghzXYZ-_ ", min_size=1, max_size=40))
    def test_non_hex_token_is_rejected(self, token):
        with pytest.raises(ConfigError):
            load_config(base_env(XIAOMI_DEVICES=devices_json({"ip": VALID_IP, "token": token})))

    @given(st.integers(min_value=1, max_value=86400))
    def test_any_positive_interval_is_accepted(self, interval):
        cfg = load_config(base_env(POLL_INTERVAL_S=str(interval)))
        assert cfg.poll_interval_s == interval


class TestConfigIsFrozen:
    def test_config_is_immutable(self):
        from dataclasses import FrozenInstanceError

        cfg = load_config(base_env())
        with pytest.raises(FrozenInstanceError):
            cfg.listen_addr = ":9999"  # type: ignore[misc]

    def test_devicespec_is_immutable(self):
        from dataclasses import FrozenInstanceError

        spec = DeviceSpec(ip="1.1.1.1", token=VALID_TOKEN)
        with pytest.raises(FrozenInstanceError):
            spec.ip = "2.2.2.2"  # type: ignore[misc]
