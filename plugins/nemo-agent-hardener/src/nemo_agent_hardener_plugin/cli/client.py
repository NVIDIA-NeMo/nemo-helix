# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Platform-access helpers shared by the CLI commands and credential resolution."""

from __future__ import annotations

import os

from nemo_helix_plugin.cli_state import current_cli_state
from nemo_helix_plugin.client.client import NemoClient


def base_url() -> str:
    """Resolve the platform base URL (matches repo convention NHX_BASE_URL / NEMO_BASE_URL)."""
    return (os.environ.get("NEMO_BASE_URL") or os.environ.get("NHX_BASE_URL") or "http://localhost:8080").rstrip("/")


def make_sdk(base: str) -> NemoClient:
    """Construct a typed platform client against *base*."""
    return NemoClient(base_url=base)


def platform_client() -> NemoClient:
    """The ``nemo`` CLI's own client, so commands carry its token, CA bundle and ``--context``.

    Outside ``nemo`` (a bare Typer app) there is no CLI state, so it falls back to an unauthenticated client.
    """
    state = current_cli_state()
    return state.typed_client(NemoClient) if state is not None else make_sdk(base_url())
