# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from abc import abstractmethod

from nemo_helix_plugin.client.client import AsyncNemoClient, NemoClient
from nemo_helix_plugin.client.endpoint import delete, get, patch, post
from nemo_helix_plugin.client.method import method
from nemo_helix_plugin.deployable_plugins.management import (
    EnableRequest,
    InstallationView,
    InstallRequest,
    ManifestReview,
    ManifestSource,
)

_INSTALLATIONS = "/apis/plugins/v2/installations"


@post("/apis/plugins/v2/preview")
@abstractmethod
def preview_manifest(*, body: ManifestSource) -> ManifestReview: ...


@post(_INSTALLATIONS)
@abstractmethod
def install_plugin(*, body: InstallRequest) -> InstallationView: ...


@get(_INSTALLATIONS + "/{name}")
@abstractmethod
def get_installation(*, name: str) -> InstallationView: ...


@patch(_INSTALLATIONS + "/{name}")
@abstractmethod
def set_plugin_enabled(*, name: str, body: EnableRequest) -> InstallationView: ...


@delete(_INSTALLATIONS + "/{name}")
@abstractmethod
def uninstall_plugin(*, name: str) -> None: ...


class _PluginMethods:
    preview_manifest = method(preview_manifest)
    install_plugin = method(install_plugin)
    get_installation = method(get_installation)
    set_plugin_enabled = method(set_plugin_enabled)
    uninstall_plugin = method(uninstall_plugin)


class DeployablePluginsClient(_PluginMethods, NemoClient):
    """Manage registry metadata using the current operator's credentials."""


class AsyncDeployablePluginsClient(_PluginMethods, AsyncNemoClient):
    """Async counterpart to DeployablePluginsClient."""
