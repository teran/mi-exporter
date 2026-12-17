"""Unit tests for ``mi_exporter.config`` (SPEC §5 / §8 / §9, SEC01/SEC02/S17).

Covers the env-driven configuration contract:

- Defaults for ``LISTEN_ADDR=:8080``, ``INTERNAL_ADDR=:8081``,
  ``POLL_INTERVAL_S=30``, ``LOG_LEVEL=info``, ``LOG_FORMAT=text``.
- Required ``XIAOMI_IP`` / ``XIAOMI_TOKEN`` fail fast (raise ``ConfigError``)
  when missing.
- ``XIAOMI_TOKEN`` is a validated 32-hex secret (S17).
- ``XIAOMI_IP`` is validated as an IP address (S17).
- The token is redacted in any repr / safe output (SEC02).
- ``LOG_FILENAME`` / ``ALLOW_DIRS`` are NOT part of the contract (L03/S04):
  the config object exposes no such fields.

Tests are hermetic: configuration is injected as a plain mapping (or via
``monkeypatch`` on ``os.environ``) — no filesystem, no network.
"""

from __future__ import annotations

import pytest
from hypothesis import given
from hypothesis import strategies as st

from mi_exporter.config import Config, ConfigError, load_config

HEX = "0123456789abcdef"
HEX_UPPER = "0123456789ABCDEF"

VALID_IP = "192.168.1.42"
VALID_TOKEN = "ab" * 16  # 32 hex chars


def base_env(**overrides) -> dict[str, str]:
    """Return a minimal valid environment dict with the given overrides applied."""
    env = {
        "XIAOMI_IP": VALID_IP,
        "XIAOMI_TOKEN": VALID_TOKEN,
    }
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

    def test_defaults_via_monkeypatched_environ(self, monkeypatch):
        monkeypatch.setenv("XIAOMI_IP", VALID_IP)
        monkeypatch.setenv("XIAOMI_TOKEN", VALID_TOKEN)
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
# Required vars fail fast (SPEC §5)
# --------------------------------------------------------------------------
class TestRequired:
    def test_missing_ip_raises(self):
        env = base_env()
        del env["XIAOMI_IP"]
        with pytest.raises(ConfigError):
            load_config(env)

    def test_empty_ip_raises(self):
        with pytest.raises(ConfigError):
            load_config(base_env(XIAOMI_IP=""))

    def test_missing_token_raises(self):
        env = base_env()
        del env["XIAOMI_TOKEN"]
        with pytest.raises(ConfigError):
            load_config(env)

    def test_empty_token_raises(self):
        with pytest.raises(ConfigError):
            load_config(base_env(XIAOMI_TOKEN=""))


# --------------------------------------------------------------------------
# IP validation (S17/S19)
# --------------------------------------------------------------------------
class TestIPValidation:
    def test_ipv4_accepted(self):
        assert load_config(base_env(XIAOMI_IP="10.0.0.5")).xiaomi_ip == "10.0.0.5"

    def test_ipv6_accepted(self):
        assert load_config(base_env(XIAOMI_IP="::1")).xiaomi_ip == "::1"

    @pytest.mark.parametrize(
        "bad",
        ["not-an-ip", "192.168.1", "192.168.1.999", "example.com", "localhost", ""],
    )
    def test_invalid_ip_rejected(self, bad):
        with pytest.raises(ConfigError):
            load_config(base_env(XIAOMI_IP=bad))


# --------------------------------------------------------------------------
# Token validation (S17) + redaction (SEC02)
# --------------------------------------------------------------------------
class TestTokenValidation:
    def test_lowercase_hex_token_accepted(self):
        assert load_config(base_env(XIAOMI_TOKEN="a" * 32)).xiaomi_token == "a" * 32

    def test_uppercase_hex_token_accepted(self):
        assert load_config(base_env(XIAOMI_TOKEN="A" * 32)).xiaomi_token == "A" * 32

    @pytest.mark.parametrize(
        "bad",
        [
            "abc",  # too short
            "a" * 33,  # too long
            "g" * 32,  # not hex
            "z" * 32,  # not hex
            "a" * 31,  # odd length
            "",  # empty
        ],
    )
    def test_invalid_token_rejected(self, bad):
        with pytest.raises(ConfigError):
            load_config(base_env(XIAOMI_TOKEN=bad))

    def test_repr_redacts_token(self):
        cfg = load_config(base_env(XIAOMI_TOKEN=VALID_TOKEN))
        assert VALID_TOKEN not in repr(cfg)
        assert "abababababababababababababababab" not in repr(cfg)

    def test_token_masked_never_equals_raw(self):
        cfg = load_config(base_env(XIAOMI_TOKEN=VALID_TOKEN))
        assert cfg.token_masked != VALID_TOKEN
        assert len(cfg.token_masked) <= 12  # short enough not to leak the secret


# --------------------------------------------------------------------------
# LOG_FORMAT / POLL_INTERVAL validation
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
        # Even if an env var is set, it must not become a config field.
        cfg = load_config(base_env(LOG_FILENAME="/var/log/app.log"))
        assert not hasattr(cfg, "log_filename")


# --------------------------------------------------------------------------
# Hypothesis property tests
# --------------------------------------------------------------------------
class TestHypothesis:
    @given(st.text(alphabet=HEX, min_size=32, max_size=32))
    def test_any_32_hex_token_is_accepted(self, token):
        cfg = load_config(base_env(XIAOMI_TOKEN=token))
        assert cfg.xiaomi_token == token

    @given(st.text(alphabet=HEX_UPPER, min_size=32, max_size=32))
    def test_any_32_uppercase_hex_token_is_accepted(self, token):
        cfg = load_config(base_env(XIAOMI_TOKEN=token))
        assert cfg.xiaomi_token == token

    @given(st.text(alphabet="ghzXYZ-_ ", min_size=1, max_size=40))
    def test_non_hex_token_is_rejected(self, token):
        with pytest.raises(ConfigError):
            load_config(base_env(XIAOMI_TOKEN=token))

    @given(st.text(alphabet=HEX, min_size=0, max_size=31))
    def test_short_hex_token_is_rejected(self, token):
        with pytest.raises(ConfigError):
            load_config(base_env(XIAOMI_TOKEN=token))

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
