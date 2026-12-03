# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Prepared upstream requests shared by backend implementations and proxy transport."""

from dataclasses import dataclass

from multidict import CIMultiDict
from nemo_helix_plugin.models.backends import ModelProviderBackendType


@dataclass
class NextRequestInfo:
    """The URL, payload, and headers passed to the upstream HTTP transport."""

    url: str
    body: bytes | None
    headers: CIMultiDict[str]
    method: str
    query_params: dict[str, str] | list[tuple[str, str]]
    preserve_encoding: bool = False
    signed: bool = False
    backend_type: ModelProviderBackendType = ModelProviderBackendType.GENERIC_HTTP
