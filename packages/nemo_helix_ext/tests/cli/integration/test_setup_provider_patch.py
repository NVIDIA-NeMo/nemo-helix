# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Setup's targeted update preserves independently configured provider settings."""

from unittest.mock import Mock

import pytest
from nemo_helix_ext.cli.commands.setup import SetupClients, _update_provider
from nemo_helix_plugin.inference_gateway.client import InferenceGatewayClient
from nemo_helix_plugin.models.client import ModelsClient
from nemo_helix_plugin.models.types import CreateModelProviderRequest
from nemo_helix_plugin.secrets.client import SecretsClient
from nhx.core.models.service import ModelsService
from nhx.testing import ClientContext, create_test_client


@pytest.mark.time_machine("2026-01-01T00:00:00Z", tick=False)
@pytest.mark.parametrize("backend_type", ["generic_http", "aws_bedrock_mantle"])
def test_setup_patch_preserves_rules_and_independent_settings(monkeypatch, backend_type):
    monkeypatch.setattr("nemo_helix_ext.cli.telemetry.emit.emit_event", Mock())
    with create_test_client(ModelsService, client_type=ClientContext) as context:
        client = ModelsClient.from_client(context.client)
        original = client.create_provider(
            workspace="default",
            body=CreateModelProviderRequest.model_validate(
                {
                    "name": "custom",
                    "backend_type": backend_type,
                    "backend_config": {"host_url": "https://old.example"}
                    if backend_type == "generic_http"
                    else {"region": "us-east-1"},
                    "description": "keep",
                    "request_path_rewrite_rules": {"default_prefix": "/custom/v1"},
                    "enabled_models": ["model"],
                    "default_extra_body": {"temperature": 0.4},
                    "required_extra_headers": {"X-Custom": "keep"},
                }
            ),
        ).data()
        clients = SetupClients(
            models=client, secrets=Mock(spec=SecretsClient), gateway=Mock(spec=InferenceGatewayClient)
        )
        _update_provider(clients, name="custom", host_url="https://new.example", secret_name=None, workspace="default")
        updated = client.get_provider(workspace="default", name="custom").data()
        assert updated.backend_type == "generic_http"
        assert updated.host_url == "https://new.example"
        assert updated.http_config.model_dump() == {
            "host_url": "https://new.example",
            "api_key_secret_name": None,
            "auth_header_format": None,
        }
        assert updated.description == original.description
        assert updated.enabled_models == original.enabled_models
        assert updated.request_path_rewrite_rules == original.request_path_rewrite_rules
        assert updated.default_extra_body == original.default_extra_body
        assert updated.required_extra_headers == original.required_extra_headers
