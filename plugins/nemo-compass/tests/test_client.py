# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from unittest.mock import patch

import pytest
from nemo_compass_plugin.platform_client import make_client
from nemo_helix_plugin.client.client import AsyncNemoClient

REMOTE_URL = "https://nemo-helix.example.com"


def test_no_base_url_uses_active_context() -> None:
    with patch("nemo_compass_plugin.platform_client.AsyncNemoClient.from_config") as from_config:
        client = make_client(None)

    from_config.assert_called_once_with()
    assert client is from_config.return_value


@pytest.mark.parametrize("base_url", ["http://localhost:8080", "http://127.0.0.1:8080"])
async def test_loopback_uses_unauthenticated_direct_client(base_url: str) -> None:
    with patch("nemo_compass_plugin.platform_client.AsyncNemoClient.from_config") as from_config:
        client = make_client(base_url)

    from_config.assert_not_called()
    assert isinstance(client, AsyncNemoClient)
    assert client.base_url.rstrip("/") == base_url
    await client.close()


def test_remote_matching_active_context_uses_its_auth() -> None:
    with (
        patch("nemo_compass_plugin.platform_client.Config.load") as load,
        patch("nemo_compass_plugin.platform_client.AsyncNemoClient.from_config") as from_config,
    ):
        load.return_value.resolve.return_value.cluster.base_url = f"{REMOTE_URL}/"
        client = make_client(REMOTE_URL)

    from_config.assert_called_once_with()
    assert client is from_config.return_value


def test_remote_other_than_active_context_is_rejected_before_auth() -> None:
    with (
        patch("nemo_compass_plugin.platform_client.Config.load") as load,
        patch("nemo_compass_plugin.platform_client.AsyncNemoClient.from_config") as from_config,
        pytest.raises(ValueError, match="nemo config use-context"),
    ):
        load.return_value.resolve.return_value.cluster.base_url = "https://other.example.com"
        make_client(REMOTE_URL)

    from_config.assert_not_called()
