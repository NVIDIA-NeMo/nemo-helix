# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Setup's targeted update preserves independently configured provider settings."""

from unittest.mock import Mock

import pytest
from nemo_helix_ext.cli.commands.setup import SetupClients, _update_provider
from nemo_helix_ext.cli.commands.setup_provider_connection import ProviderConnectionAPI, ProviderWritePlan
from nemo_helix_plugin.inference_gateway.client import InferenceGatewayClient
from nemo_helix_plugin.models.client import ModelsClient
from nemo_helix_plugin.models.types import CreateModelProviderRequest
from nemo_helix_plugin.secrets.client import SecretsClient
from nhx.core.models.service import ModelsService
from nhx.core.secrets.service import SecretsService
from nhx.testing import ClientContext, create_test_client


@pytest.mark.time_machine("2026-01-01T00:00:00Z", tick=False)
@pytest.mark.parametrize(
    "backend_type, backend_config",
    [
        ("generic_http", {"host_url": "https://old.example"}),
        ("aws_bedrock_mantle", {"region": "us-east-1"}),
    ],
)
def test_setup_patch_preserves_rules_and_independent_settings(monkeypatch, backend_type, backend_config):
    monkeypatch.setattr("nemo_helix_ext.cli.telemetry.emit.emit_event", Mock())
    with create_test_client(ModelsService, client_type=ClientContext) as context:
        client = ModelsClient.from_client(context.client)
        original = client.create_provider(
            workspace="default",
            body=CreateModelProviderRequest.model_validate(
                {
                    "name": "custom",
                    "backend_type": backend_type,
                    "backend_config": backend_config,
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
        _update_provider(
            clients,
            name="custom",
            host_url="https://new.example",
            secret_name=None,
            workspace="default",
            plan=ProviderWritePlan(ProviderConnectionAPI.NESTED_PATCH, original),
        )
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


@pytest.mark.time_machine("2026-01-01T00:00:00Z", tick=False)
def test_setup_discovers_real_platform_schema_before_registration(monkeypatch):
    from nemo_helix_ext.cli.commands.setup import _register_provider_interactive

    monkeypatch.setattr("nemo_helix_ext.cli.telemetry.emit.emit_event", Mock())
    with create_test_client(ModelsService, SecretsService, client_type=ClientContext, access_log=True) as context:
        clients = SetupClients(
            models=ModelsClient.from_client(context.client),
            secrets=SecretsClient.from_client(context.client),
            gateway=InferenceGatewayClient.from_client(context.client),
        )
        for host in ("https://old.example", "https://new.example"):
            _register_provider_interactive(
                clients, provider_name="custom", host_url=host, api_key="synthetic-key", workspace="default"
            )
            result = clients.models.get_provider(name="custom", workspace="default").data()
            assert result.host_url == host
            assert result.http_config.api_key_secret_name == "custom-api-key"
        assert context.access_log is not None
        entries = context.access_log.requests
        calls = [(entry.method, entry.path) for entry in entries]
        assert calls.count(("GET", "/openapi.json")) == 2
        first_secret_write = next(
            i for i, (method, path) in enumerate(calls) if method == "POST" and "/secrets" in path
        )
        assert calls.index(("GET", "/openapi.json")) < first_secret_write
        assert ("POST", "/apis/models/v2/workspaces/default/providers") in calls
        assert ("PATCH", f"/apis/models/v2/workspaces/default/providers/by-id/{result.id}") in calls
        assert not any(method == "PUT" and "/providers" in path for method, path in calls)
