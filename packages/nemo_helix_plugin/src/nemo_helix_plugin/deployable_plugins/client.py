# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from abc import abstractmethod

from nemo_helix_plugin.client.client import AsyncNemoClient, NemoClient
from nemo_helix_plugin.client.endpoint import delete, get, patch, post, single_attempt
from nemo_helix_plugin.client.method import method
from nemo_helix_plugin.deployable_plugins.management import (
    EnableRequest,
    InstallationPrecondition,
    InstallationView,
    InstallRequest,
    ManifestReview,
    ManifestSource,
    PluginJSONBody,
)
from pydantic import JsonValue

_INSTALLATIONS = "/apis/plugins/v2/installations"


@post("/apis/plugins/v2/preview")
@abstractmethod
def preview_manifest(*, body: ManifestSource) -> ManifestReview: ...


@single_attempt
@post(_INSTALLATIONS)
@abstractmethod
def install_plugin(*, body: InstallRequest) -> InstallationView: ...


@get(_INSTALLATIONS + "/{name}")
@abstractmethod
def get_installation(*, name: str) -> InstallationView: ...


@single_attempt
@patch(_INSTALLATIONS + "/{name}")
@abstractmethod
def set_plugin_enabled(*, name: str, body: EnableRequest) -> InstallationView: ...


@single_attempt
@delete(_INSTALLATIONS + "/{name}")
@abstractmethod
def uninstall_plugin(*, name: str, query_params: InstallationPrecondition) -> None: ...


_CALL = "/apis/plugins/v2/workspaces/{workspace}/calls/{name}/{endpoint:path}"


@get(_CALL)
@abstractmethod
def read_plugin(
    *, workspace: str, name: str, endpoint: str, query_params: dict[str, str] | None = None
) -> JsonValue: ...


@single_attempt
@post(_CALL)
@abstractmethod
def write_plugin(
    *, workspace: str, name: str, endpoint: str, body: PluginJSONBody, query_params: dict[str, str] | None = None
) -> JsonValue: ...


class _PluginMethods:
    read_plugin = method(read_plugin)
    write_plugin = method(write_plugin)
    preview_manifest = method(preview_manifest)
    install_plugin = method(install_plugin)
    get_installation = method(get_installation)
    set_plugin_enabled = method(set_plugin_enabled)
    uninstall_plugin = method(uninstall_plugin)


class DeployablePluginsClient(_PluginMethods, NemoClient):
    """Manage registry metadata using the current operator's credentials."""


class AsyncDeployablePluginsClient(_PluginMethods, AsyncNemoClient):
    """Async counterpart to DeployablePluginsClient."""
