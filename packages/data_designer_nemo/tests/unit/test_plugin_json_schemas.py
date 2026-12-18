# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import data_designer.config as dd
import pytest
from data_designer.plugins.plugin import PluginType
from data_designer.plugins.registry import PluginRegistry

_PLUGINS = [plugin for plugin_type in PluginType for plugin in PluginRegistry().get_plugins(plugin_type)]


@pytest.mark.parametrize("plugin", _PLUGINS, ids=lambda plugin: plugin.name)
def test_installed_plugin_config_renders_json_schema(plugin) -> None:
    plugin.config_cls.model_json_schema(mode="validation")


def test_data_designer_config_renders_json_schema_with_all_plugins() -> None:
    dd.DataDesignerConfig.model_json_schema(mode="validation")
