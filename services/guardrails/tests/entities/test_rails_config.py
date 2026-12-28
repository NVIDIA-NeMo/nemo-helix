# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for RailsConfig and Model entity behavior."""

import pytest
import yaml
from nemoguardrails import RailsConfig as LibraryRailsConfig
from nhx.guardrails.entities.values._private import (
    _UNSUPPORTED_MODEL_TASKS,
    GenerationOptions,
    GenerationRailsOptions,
    JailbreakDetectionConfig,
    Model,
    Rails,
    RailsConfig,
)
from pydantic import ValidationError


@pytest.mark.parametrize(
    "host, authority",
    [
        ("nim.example.com", "nim.example.com"),
        ("192.0.2.1", "192.0.2.1"),
        ("2001:db8::1", "[2001:db8::1]"),
        ("[2001:db8::1]", "[2001:db8::1]"),
    ],
)
def test_deprecated_jailbreak_nim_host_preserves_url_authority(host: str, authority: str):
    config = JailbreakDetectionConfig.model_validate({"nim_url": host, "nim_port": 9000})
    assert config.nim_base_url == f"http://{authority}:9000/v1"


def _expected_error(model_type: str) -> str:
    detail = _UNSUPPORTED_MODEL_TASKS[model_type]
    return f"Model for task '{model_type}' cannot be manually set. {detail}"


class TestModelTypeValidation:
    """Tests for the Model validator that blocks unsupported model types."""

    def test_generate_user_intent_model_type_is_rejected(self):
        with pytest.raises(ValidationError) as exc_info:
            Model(type="generate_user_intent", engine="nim", model="workspace/some-model")
        assert _expected_error("generate_user_intent") in str(exc_info.value)

    def test_generate_user_intent_rejected_in_rails_config(self):
        with pytest.raises(ValidationError) as exc_info:
            RailsConfig.model_validate(
                {
                    "models": [
                        {"type": "generate_user_intent", "engine": "nim", "model": "workspace/some-model"},
                    ]
                }
            )
        assert _expected_error("generate_user_intent") in str(exc_info.value)


class TestRailsConfigExtraFields:
    """Tests verifying that RailsConfig correctly ignores extra fields.

    IMPORTANT: RailsConfig is configured with `extra = "ignore"` which means:
    - Extra fields in input data are silently ignored during validation
    - Extra fields are NOT stored on the model
    - model_dump() only returns defined fields

    This behavior is critical for compatibility with nemoguardrails configs
    that may contain fields we don't model in our schema.
    """

    def test_extra_fields_ignored_during_validation(self):
        """Test that extra fields in input data don't cause validation errors."""
        # This should NOT raise a validation error
        config = RailsConfig.model_validate(
            {
                "unknown_field": "should be ignored",
                "another_extra": {"nested": "data"},
                "passthrough": True,
            }
        )

        # Valid field should be set
        assert config.passthrough is True

    def test_extra_fields_not_stored_on_model(self):
        """Test that extra fields are not stored as attributes on the model."""
        config = RailsConfig.model_validate(
            {
                "some_nemo_specific_field": "value",
                "passthrough": True,
            }
        )

        # Extra field should not be accessible as an attribute
        assert not hasattr(config, "some_nemo_specific_field")

    def test_extra_fields_not_in_model_dump(self):
        """Test that model_dump() only returns defined schema fields."""
        config = RailsConfig.model_validate(
            {
                "extra_field_1": "ignored",
                "extra_field_2": 123,
                "passthrough": True,
                "models": [{"model": "test/model", "type": "main", "engine": "nim"}],
            }
        )

        dumped = config.model_dump()

        # Extra fields should not appear in dump
        assert "extra_field_1" not in dumped
        assert "extra_field_2" not in dumped

        # Valid fields should appear
        assert dumped["passthrough"] is True
        assert len(dumped["models"]) == 1

    def test_model_dump_keys_match_model_fields(self):
        """Test that all keys in model_dump are defined in model_fields."""
        config = RailsConfig.model_validate(
            {
                "random_extra_key": "should not appear",
                "passthrough": True,
            }
        )

        dumped = config.model_dump()
        model_field_keys = set(RailsConfig.model_fields.keys())

        # Every key in the dump should be a defined model field
        for key in dumped.keys():
            assert key in model_field_keys, f"Unexpected key '{key}' in model_dump"

    def test_extra_ignore_config_is_set(self):
        """Test that RailsConfig has extra='ignore' configured.

        This is a safeguard test - if someone changes the extra setting,
        this test will fail and alert them to the implications.
        """
        # Access the model config to verify extra setting
        # In Pydantic v2, this is in model_config or the Config class
        config_extra = getattr(RailsConfig, "model_config", {}).get("extra")
        if config_extra is None:
            # Check legacy Config class
            config_class = getattr(RailsConfig, "Config", None)
            if config_class:
                config_extra = getattr(config_class, "extra", None)

        assert config_extra == "ignore", (
            "RailsConfig.extra must be 'ignore' to maintain compatibility with "
            "nemoguardrails configs that may contain fields we don't model. "
            "Changing this will break config loading."
        )


class TestDeprecatedToolRailNames:
    """NeMo Guardrails 0.25 renamed ``tool_output``/``tool_input`` to ``tool_call``/``tool_result``.

    Configs and requests written with the old names must keep working, and only the new names may reach
    the library, which rejects a payload that sets both names for one rail.
    """

    def test_stored_config_with_old_names_loads_under_new_names(self):
        rails = Rails.model_validate(
            {"tool_output": {"flows": ["check call"]}, "tool_input": {"flows": ["check result"]}}
        )

        dumped = rails.model_dump(exclude_none=True)

        assert dumped["tool_call"]["flows"] == ["check call"]
        assert dumped["tool_result"]["flows"] == ["check result"]
        assert "tool_output" not in dumped
        assert "tool_input" not in dumped

    def test_library_accepts_a_config_migrated_from_old_names(self):
        rails = Rails.model_validate(
            {"tool_output": {"flows": ["check call"]}, "tool_input": {"flows": ["check result"]}}
        )

        library_config = LibraryRailsConfig.from_content(
            yaml_content=yaml.safe_dump({"models": [], "rails": rails.model_dump(exclude_none=True)})
        )

        assert library_config.rails.tool_call.flows == ["check call"]
        assert library_config.rails.tool_result.flows == ["check result"]

    def test_serialized_config_reloads(self):
        """A dump without ``exclude_none`` carries the deprecated keys as null, which must not count as set."""
        rails = Rails.model_validate({"tool_call": {"flows": ["check call"]}})

        reloaded = Rails.model_validate(rails.model_dump())

        assert reloaded.tool_call is not None
        assert reloaded.tool_call.flows == ["check call"]

    @pytest.mark.parametrize("old_name, new_name", [("tool_output", "tool_call"), ("tool_input", "tool_result")])
    def test_setting_both_names_for_one_rail_is_rejected(self, old_name: str, new_name: str):
        with pytest.raises(ValidationError, match=f"use rails.{new_name}"):
            Rails.model_validate({old_name: {"flows": ["a"]}, new_name: {"flows": ["a"]}})

    def test_generation_option_with_old_name_sets_new_name(self):
        options = GenerationRailsOptions.model_validate({"tool_output": False})

        assert options.tool_call is False
        assert options.model_dump(exclude_unset=True) == {"tool_call": False}

    def test_rail_list_option_accepts_old_and_new_names(self):
        old = GenerationOptions.model_validate({"rails": ["input", "tool_output", "tool_input"]}).rails
        new = GenerationOptions.model_validate({"rails": ["input", "tool_call", "tool_result"]}).rails

        assert old.model_dump() == new.model_dump()
        assert new.tool_call is True and new.tool_result is True and new.output is False
