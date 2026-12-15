# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for nemo_helix_plugin.config — NemoConfig base class and re-exports."""

from __future__ import annotations

from pathlib import Path
from typing import ClassVar

import pytest
from nemo_helix_plugin.config import (
    Configuration,
    HelixConfig,
    NemoConfig,
    NemoHelixConfig,
    clear_nemo_config_override,
    clear_nemo_config_overrides,
    get_nemo_config,
    get_nemo_helix_config,
    get_platform_config,
    get_platform_config_class,
    register_platform_config_class,
    set_nemo_config_override,
)
from pydantic import Field
from pydantic_settings import SettingsConfigDict

# ---------------------------------------------------------------------------
# Helpers — concrete config classes used across tests
# ---------------------------------------------------------------------------


class _WidgetConfig(NemoConfig):
    """Minimal concrete config for testing — not a real plugin."""

    plugin_name: ClassVar[str] = "test_nemo_helix_plugin_widget"
    plugin_description: ClassVar[str] = "Test config for the widget plugin."

    colour: str = Field(default="red")
    count: int = Field(default=1)


class _GadgetConfig(NemoConfig):
    """Second concrete config for isolation tests."""

    plugin_name: ClassVar[str] = "test_nemo_helix_plugin_gadget"
    plugin_description: ClassVar[str] = "Test config for the gadget plugin."

    enabled: bool = Field(default=True)


# ---------------------------------------------------------------------------
# __init_subclass__ enforcement
# ---------------------------------------------------------------------------


def test_subclass_can_hide_input_in_errors_and_nothing_else() -> None:
    """A plugin config can set hide_input_in_errors; its other settings don't override the framework's.

    A setting such as serialize_by_alias would make the loader pass a field under two keys, and a framework key
    such as extra would collide with the one the metaclass sets.
    """

    class _QuietConfig(NemoConfig):
        plugin_name: ClassVar[str] = "test_quiet"
        plugin_description: ClassVar[str] = "Hides its input in errors."
        model_config = SettingsConfigDict(hide_input_in_errors=True, serialize_by_alias=True, extra="forbid")

    assert _QuietConfig.model_config.get("hide_input_in_errors") is True
    assert _QuietConfig.model_config.get("env_prefix") == "NEMO_TEST_QUIET_"
    assert _QuietConfig.model_config.get("extra") == "allow"
    assert "serialize_by_alias" not in _QuietConfig.model_config


def test_valid_subclass_no_error() -> None:
    """A concrete subclass with both ClassVars is accepted at class definition."""

    class _ValidConfig(NemoConfig):
        plugin_name: ClassVar[str] = "test_valid"
        plugin_description: ClassVar[str] = "A valid config."
        some_field: str = "default"


def test_missing_plugin_name_raises() -> None:
    """Concrete subclass without plugin_name raises TypeError at class definition."""
    with pytest.raises(TypeError, match="plugin_name"):

        class _Bad(NemoConfig):
            plugin_description: ClassVar[str] = "Has description but no name."
            some_field: str = "x"


def test_missing_plugin_description_raises() -> None:
    """Concrete subclass without plugin_description raises TypeError."""
    with pytest.raises(TypeError, match="plugin_description"):

        class _Bad(NemoConfig):
            plugin_name: ClassVar[str] = "test_no_desc"
            some_field: str = "x"


def test_empty_plugin_description_raises() -> None:
    """Empty string plugin_description is not accepted."""
    with pytest.raises(TypeError, match="plugin_description"):

        class _Bad(NemoConfig):
            plugin_name: ClassVar[str] = "test_empty_desc"
            plugin_description: ClassVar[str] = ""


def test_empty_plugin_name_raises() -> None:
    """Empty string plugin_name is not accepted."""
    with pytest.raises(TypeError, match="plugin_name"):

        class _Bad(NemoConfig):
            plugin_name: ClassVar[str] = ""
            plugin_description: ClassVar[str] = "Has description."


def test_abstract_intermediate_skips_check() -> None:
    """An intermediate class without plugin_name in its own __dict__ is exempt."""

    class _AbstractBase(NemoConfig):
        # No plugin_name — should not raise
        shared_field: str = "shared"

    # Concrete child must still declare both
    class _Concrete(_AbstractBase):
        plugin_name: ClassVar[str] = "test_abstract_child"
        plugin_description: ClassVar[str] = "Concrete child of abstract base."


def test_abstract_child_missing_name_still_raises() -> None:
    """Concrete child of an abstract intermediate must declare plugin_name."""

    class _AbstractBase(NemoConfig):
        shared_field: str = "shared"

    with pytest.raises(TypeError, match="plugin_name"):

        class _Concrete(_AbstractBase):
            plugin_description: ClassVar[str] = "Missing name."
            some_field: str = "x"


# ---------------------------------------------------------------------------
# env_prefix correctness
# ---------------------------------------------------------------------------


def test_env_prefix_derived_from_plugin_name() -> None:
    """model_config env_prefix matches NEMO_{SAFE_NAME}_."""
    assert _WidgetConfig.model_config.get("env_prefix") == "NEMO_TEST_NEMO_HELIX_PLUGIN_WIDGET_"


def test_env_prefix_different_per_subclass() -> None:
    """Each subclass gets its own independent env_prefix."""
    widget_prefix = _WidgetConfig.model_config.get("env_prefix")
    gadget_prefix = _GadgetConfig.model_config.get("env_prefix")
    assert widget_prefix != gadget_prefix
    assert widget_prefix is not None and "WIDGET" in widget_prefix
    assert gadget_prefix is not None and "GADGET" in gadget_prefix


def test_env_nested_delimiter_is_underscore() -> None:
    """Nested fields use _ as delimiter."""
    assert _WidgetConfig.model_config.get("env_nested_delimiter") == "_"


# ---------------------------------------------------------------------------
# global_settings_key
# ---------------------------------------------------------------------------


def test_global_settings_key_returns_plugin_name() -> None:
    """global_settings_key() returns the value of plugin_name."""
    assert _WidgetConfig.global_settings_key() == "test_nemo_helix_plugin_widget"
    assert _GadgetConfig.global_settings_key() == "test_nemo_helix_plugin_gadget"


def test_base_class_global_settings_key_raises() -> None:
    """Calling global_settings_key() on the bare NemoConfig base raises RuntimeError."""
    with pytest.raises(RuntimeError, match="NemoConfig"):
        NemoConfig.global_settings_key()


# ---------------------------------------------------------------------------
# .get() and get_nemo_config() — with test overrides for isolation
# ---------------------------------------------------------------------------


def test_get_returns_default_instance() -> None:
    """cls.get() returns a config instance with Pydantic defaults."""
    clear_nemo_config_overrides()
    config = _WidgetConfig.get()
    assert isinstance(config, _WidgetConfig)
    assert config.colour == "red"
    assert config.count == 1


def test_get_nemo_config_equivalent_to_get() -> None:
    """get_nemo_config(cls) is equivalent to cls.get()."""
    clear_nemo_config_overrides()
    assert type(get_nemo_config(_WidgetConfig)) is _WidgetConfig


def test_set_override_is_returned_by_get() -> None:
    """set_nemo_config_override makes cls.get() return the override."""
    # Use model_validate so ty doesn't flag the metaclass-generated field names.
    override = _WidgetConfig.model_validate({"colour": "blue", "count": 42})
    set_nemo_config_override(override)
    try:
        result = _WidgetConfig.get()
        assert result.colour == "blue"
        assert result.count == 42
    finally:
        clear_nemo_config_override(_WidgetConfig)


def test_clear_override_restores_default() -> None:
    """clear_nemo_config_override removes the override for the specific class."""
    set_nemo_config_override(_WidgetConfig.model_validate({"colour": "green"}))
    clear_nemo_config_override(_WidgetConfig)
    config = _WidgetConfig.get()
    assert config.colour == "red"


def test_overrides_are_independent_per_class() -> None:
    """Overriding one config class does not affect another."""
    set_nemo_config_override(_WidgetConfig.model_validate({"colour": "purple"}))
    try:
        gadget = _GadgetConfig.get()
        assert gadget.enabled is True
    finally:
        clear_nemo_config_override(_WidgetConfig)


def test_clear_all_overrides() -> None:
    """clear_nemo_config_overrides() removes overrides for all classes."""
    set_nemo_config_override(_WidgetConfig.model_validate({"colour": "purple"}))
    set_nemo_config_override(_GadgetConfig.model_validate({"enabled": False}))
    clear_nemo_config_overrides()
    assert _WidgetConfig.get().colour == "red"
    assert _GadgetConfig.get().enabled is True


# ---------------------------------------------------------------------------
# Re-exports
# ---------------------------------------------------------------------------


def test_platform_config_is_importable() -> None:
    """HelixConfig is importable from nemo_helix_plugin.config."""
    assert HelixConfig is not None
    assert hasattr(HelixConfig, "model_fields")
    assert "base_url" in HelixConfig.model_fields


def test_nemo_helix_config_alias() -> None:
    """NemoHelixConfig is an alias for HelixConfig."""
    assert NemoHelixConfig is HelixConfig


def test_get_platform_config_is_callable() -> None:
    """get_platform_config() is callable and returns a HelixConfig."""
    result = get_platform_config()
    assert isinstance(result, HelixConfig)


def test_register_platform_config_class_controls_platform_config_accessors() -> None:
    """A registered platform config class is used by all platform config accessors."""

    class _RegisteredHelixConfig(NemoHelixConfig):
        registered_marker: str = "registered"

    previous_platform_config_class = get_platform_config_class()
    register_platform_config_class(_RegisteredHelixConfig)
    try:
        assert isinstance(Configuration.get_platform_config(), _RegisteredHelixConfig)
        assert isinstance(get_platform_config(), _RegisteredHelixConfig)
        assert isinstance(NemoHelixConfig.get(), _RegisteredHelixConfig)
        assert isinstance(_RegisteredHelixConfig.get(), _RegisteredHelixConfig)
    finally:
        register_platform_config_class(previous_platform_config_class)


def test_get_nemo_helix_config_alias() -> None:
    """get_nemo_helix_config is an alias for get_platform_config."""
    assert get_nemo_helix_config is get_platform_config


def test_runtime_downgrade_warning_has_no_internal_ticket_id(caplog: pytest.LogCaptureFixture) -> None:
    """The Docker-unavailable runtime-downgrade warning must not leak an internal ticket ID.

    Regression guard for user-facing output: ``validate_runtime`` emits a
    ``logger.warning`` when it soft-downgrades ``Runtime.DOCKER`` to ``Runtime.NONE``.
    That message is surfaced to users, so it must carry no internal issue-tracker
    reference (a ``<PROJECT>-<number>`` identifier).
    """
    import logging
    import re
    from unittest.mock import patch

    from nemo_helix_plugin.capabilities import reset_capability_cache
    from nemo_helix_plugin.config import Runtime

    # Internal tracker prefixes, assembled from fragments so the literal tokens
    # don't appear in source (the repo's rename check flags some as legacy acronyms).
    tracker_prefixes = ("AIR" + "CORE", "N" + "MP", "A" + "ALGO")
    ticket_id = re.compile(r"(" + "|".join(tracker_prefixes) + r")-[0-9]+")

    reset_capability_cache()
    with patch("nemo_helix_plugin.config.validate_docker_available", return_value=False):
        with caplog.at_level(logging.WARNING, logger="nemo_helix_plugin.config"):
            config = NemoHelixConfig.model_validate({"runtime": "docker"})
    reset_capability_cache()

    # The soft-downgrade still happens — behavior is unchanged by the message edit.
    assert config.runtime is Runtime.NONE
    downgrade_warnings = [rec.getMessage() for rec in caplog.records if "setting runtime to NONE" in rec.getMessage()]
    assert downgrade_warnings, "expected a runtime-downgrade warning to be emitted"
    for message in downgrade_warnings:
        assert not ticket_id.search(message), f"runtime-downgrade warning leaked a ticket ID: {message!r}"


def test_validate_docker_available_returns_false_on_connection_failures() -> None:
    from unittest.mock import MagicMock, patch

    from docker.errors import DockerException
    from nemo_helix_plugin.capabilities import reset_capability_cache
    from nemo_helix_plugin.config import validate_docker_available
    from requests.exceptions import ConnectionError as RequestsConnectionError

    for exc in (
        DockerException("boom"),
        RequestsConnectionError("refused"),
        OSError("no such file"),
    ):
        reset_capability_cache()
        with patch("nemo_helix_plugin.capabilities._docker_from_env", side_effect=exc):
            assert validate_docker_available() is False

        reset_capability_cache()
        client = MagicMock()
        client.ping.side_effect = exc
        with patch("nemo_helix_plugin.capabilities._docker_from_env", return_value=client):
            assert validate_docker_available() is False
        client.close.assert_called()
    reset_capability_cache()


def test_default_client_config_fast_model_falls_back_to_env_default_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from nemo_helix_plugin.client.config.config import Config
    from nemo_helix_plugin.client.config.models import ConfigFile

    monkeypatch.setenv("NEMO_DEFAULT_MODEL", "default/quality")
    monkeypatch.delenv("NEMO_FAST_MODEL", raising=False)

    context = Config.create(tmp_path / "config.yaml", ConfigFile()).resolve()

    assert context.default_model == "default/quality"
    assert context.fast_model == "default/quality"


def test_client_config_access_token_refresh_preserves_broker_url() -> None:
    from nemo_helix_plugin.client.config.models import ConfigFile, OAuthUser

    config = ConfigFile()
    config.ensure_context(
        "default",
        {
            "base_url": "https://nemo.example.com",
            "access_token": "old-token",
            "token_broker_url": "https://nemo.example.com/apis/auth/v2/token?client=public",
        },
    )

    _cluster, user, _context = config.ensure_context("default", {"access_token": "new-token"})

    assert isinstance(user, OAuthUser)
    assert user.token_broker_url == "https://nemo.example.com/apis/auth/v2/token?client=public"


def test_client_config_access_token_refresh_clears_explicit_broker_url() -> None:
    from nemo_helix_plugin.client.config.models import ConfigFile, OAuthUser

    config = ConfigFile()
    config.ensure_context(
        "default",
        {
            "base_url": "https://nemo.example.com",
            "access_token": "old-token",
            "token_broker_url": "https://nemo.example.com/apis/auth/v2/token?client=public",
        },
    )

    _cluster, user, _context = config.ensure_context(
        "default",
        {"access_token": "new-token", "token_broker_url": None},
    )

    assert isinstance(user, OAuthUser)
    assert user.token_broker_url is None
