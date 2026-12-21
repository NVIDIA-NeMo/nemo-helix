# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Shared typed platform client construction for Compass read methods."""

from urllib.parse import urlparse

from nemo_helix_plugin.client.client import AsyncNemoClient
from nemo_helix_plugin.client.config.config import Config

# Loopback hosts are served by an unauthenticated local platform; attaching
# (and refreshing) OAuth tokens there is both unnecessary and a failure mode
# when the cached token is stale and OIDC discovery against localhost fails.
LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1", "0.0.0.0"})


def make_client(base_url: str | None) -> AsyncNemoClient:
    """Construct an :class:`AsyncNemoClient` for ``base_url``.

    - No ``base_url``: use the active nhx context for both URL and auth.
    - Loopback ``base_url``: direct mode (local platform is unauthenticated).
    - Any other ``base_url``: use the active nhx context, which must point at
      that URL. Switch with ``nemo config use-context`` to target another platform.
    """
    if not base_url:
        return AsyncNemoClient.from_config()

    host = (urlparse(base_url).hostname or "").lower()
    if host in LOOPBACK_HOSTS:
        return AsyncNemoClient(base_url=base_url)

    context_url = str(Config.load().resolve().cluster.base_url)
    if context_url.rstrip("/") != base_url.rstrip("/"):
        raise ValueError(
            f"the active nhx context targets {context_url}, not {base_url}; "
            "run `nemo config use-context` to select that platform first"
        )
    return AsyncNemoClient.from_config()
