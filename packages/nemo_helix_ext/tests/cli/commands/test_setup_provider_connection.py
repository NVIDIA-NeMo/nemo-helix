# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Setup negotiates provider writes before touching credentials, over its own client."""

import copy
import json
from unittest.mock import Mock

import httpx
import pytest
from nemo_helix_ext.cli.commands import setup
from nemo_helix_ext.cli.commands.setup import SetupClients
from nemo_helix_ext.cli.commands.setup_provider_connection import ProviderConnectionAPI, prepare_provider_write
from nemo_helix_plugin.client.client import NemoClient
from nemo_helix_plugin.client.errors import NemoHTTPError, NemoResponseValidationError, NemoTransportError
from nemo_helix_plugin.inference_gateway.client import InferenceGatewayClient
from nemo_helix_plugin.models.client import ModelsClient
from nemo_helix_plugin.secrets.client import SecretsClient
from nhx.core.models.service import ModelsService

PROVIDERS = "/apis/models/v2/workspaces/default/providers"
SECRETS = "/apis/secrets/v2/workspaces/default/secrets"
PATH = "/apis/models/v2/workspaces/{workspace}/providers"
FIXED_TIME = "2026-01-01T00:00:00Z"
EXISTING_PROVIDER = {
    "id": "model-provider-example",
    "db_version": 7,
    "name": "openai",
    "workspace": "default",
    "created_at": FIXED_TIME,
    "updated_at": FIXED_TIME,
    "host_url": "https://old.example",
    "api_key_secret_name": "previous-key",
    "auth_header_format": "X-Token: <auth_secret>",
    "description": "keep me",
    "enabled_models": ["my-model"],
    "default_extra_body": {"temperature": 0.5},
    "default_extra_headers": {"X-Version": "keep"},
    "required_extra_body": {"max_tokens": 100},
    "required_extra_headers": {"X-Required": "keep"},
    "calls_back_as_caller": True,
    "project": "my-project",
    "model_deployment_id": "my-deployment",
    "status": "READY",
    "status_message": "healthy",
}


def document_for(api):
    # Use the actual server request schemas, including raw FastAPI refs/unions.
    document = copy.deepcopy(ModelsService().app.openapi())
    document["paths"] = {"/apis/models" + path: value for path, value in document["paths"].items()}
    if api != ProviderConnectionAPI.NESTED_PATCH:
        document["paths"].pop(PATH + "/by-id/{provider_id}")
    if api == ProviderConnectionAPI.LEGACY_PUT:
        fields = {
            key: {"type": "string"}
            for key in EXISTING_PROVIDER
            if key not in ("name", "workspace", "created_at", "updated_at", "id", "db_version")
        }
        for path, method in [(PATH, "post"), (PATH + "/{name}", "put")]:
            document["paths"][path][method]["requestBody"] = {
                "content": {
                    "application/json": {
                        "schema": {
                            "type": "object",
                            "properties": fields | ({"name": {"type": "string"}} if method == "post" else {}),
                        }
                    }
                }
            }
    return document


class Platform:
    def __init__(self, api, version="dev", existing=True):
        self.document = document_for(api)
        self.version = version
        self.existing = existing
        self.requests = []
        self.failures = {}
        self.provider = copy.deepcopy(EXISTING_PROVIDER)
        if api != ProviderConnectionAPI.LEGACY_PUT:
            self.provider["request_path_rewrite_rules"] = {"default_prefix": "/custom"}

    def __call__(self, request):
        self.requests.append(request)
        path = request.url.path
        assert request.headers["authorization"] == "Bearer platform-test-token"
        assert request.headers["x-client-header"] == "preserved"
        if path in self.failures:
            failure = self.failures[path]
            if isinstance(failure, Exception):
                raise failure
            return httpx.Response(failure, json={"detail": "unavailable"})
        if path == "/cluster-info":
            return httpx.Response(200, json={"platform_version": self.version, "revision": "dev"})
        if path == "/openapi.json":
            return httpx.Response(200, json=self.document)
        if path == PROVIDERS + "/openai" and request.method == "GET":
            return httpx.Response(200, json=self.provider) if self.existing else httpx.Response(404)
        if path.startswith(SECRETS):
            return httpx.Response(
                200,
                json={
                    "name": "openai-api-key",
                    "workspace": "default",
                    "created_at": FIXED_TIME,
                    "updated_at": FIXED_TIME,
                },
            )
        if path.startswith(PROVIDERS) and request.method != "GET":
            return httpx.Response(200, json=self.provider)
        raise AssertionError(f"Unexpected {request.method} {path}")

    def clients(self):
        client = NemoClient(
            base_url="https://platform.example",
            workspace="default",
            http_client=httpx.Client(transport=httpx.MockTransport(self)),
            default_headers={"Authorization": "Bearer platform-test-token", "X-Client-Header": "preserved"},
        )
        return SetupClients(
            ModelsClient.from_client(client),
            SecretsClient.from_client(client),
            InferenceGatewayClient.from_client(client),
        )

    def writes(self):
        return [r for r in self.requests if r.method != "GET"]


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.setattr(setup.emit, "emit_event", Mock())
    monkeypatch.setattr(
        setup, "_validate_api_key", lambda *args, **kwargs: setup.KeyValidationResult(setup.KeyValidationStatus.VALID)
    )
    for key, _ in setup._AUTO_ENV_VARS:
        monkeypatch.delenv(key, raising=False)


@pytest.mark.parametrize("api", list(ProviderConnectionAPI))
@pytest.mark.parametrize("version", ["0.11.1", "0.12.0rc1", "0.13.0", "dev", "0.0.0", "unexpected"])
def test_server_schema_overrides_release_guess(api, version):
    platform = Platform(api, version)
    plan = prepare_provider_write(platform.clients().models, "openai", "default")
    assert plan.api == api
    assert [r.url.path for r in platform.requests] == ["/openapi.json", PROVIDERS + "/openai"]


@pytest.mark.parametrize("api", list(ProviderConnectionAPI))
@pytest.mark.parametrize("existing", [False, True])
@pytest.mark.parametrize("automatic", [False, True])
def test_setup_uses_advertised_shape_before_secret_mutation(api, existing, automatic, monkeypatch):
    platform = Platform(api, existing=existing)
    clients = platform.clients()
    if automatic:
        monkeypatch.setenv("OPENAI_API_KEY", "synthetic-provider-key")
        assert setup._auto_setup(clients, "default") == "openai"
    else:
        setup._register_provider_interactive(
            clients,
            provider_name="openai",
            host_url="https://api.openai.com/v1",
            api_key="synthetic-provider-key",
            workspace="default",
        )
    assert [r.url.path for r in platform.requests[:2]] == ["/openapi.json", PROVIDERS + "/openai"]
    assert not any(r.url.path == "/cluster-info" for r in platform.requests)
    assert sum(r.url.path == "/openapi.json" for r in platform.requests) == 1
    assert platform.writes()[0].url.path == SECRETS + "/openai-api-key"
    write = platform.writes()[1]
    assert write.method == ("POST" if not existing else "PATCH" if api == ProviderConnectionAPI.NESTED_PATCH else "PUT")
    payload = json.loads(write.content)
    connection = payload if api == ProviderConnectionAPI.LEGACY_PUT else payload["backend_config"]
    assert connection["host_url"] == "https://api.openai.com/v1"
    assert connection["api_key_secret_name"] == "openai-api-key"
    if api == ProviderConnectionAPI.LEGACY_PUT:
        assert "backend_config" not in payload and "backend_type" not in payload
    else:
        assert "host_url" not in payload and payload["backend_type"] == "generic_http"
    if existing and api != ProviderConnectionAPI.NESTED_PATCH:
        for field in [
            "description",
            "project",
            "enabled_models",
            "model_deployment_id",
            "default_extra_body",
            "default_extra_headers",
            "required_extra_body",
            "required_extra_headers",
            "calls_back_as_caller",
            "status",
            "status_message",
        ]:
            assert payload[field] == EXISTING_PROVIDER[field]
        assert connection.get("auth_header_format") is None
        if api == ProviderConnectionAPI.NESTED_PUT:
            assert payload["request_path_rewrite_rules"] == {"default_prefix": "/custom", "model_prefix_overrides": []}
    if existing and api == ProviderConnectionAPI.NESTED_PATCH:
        assert write.url.path == PROVIDERS + "/by-id/model-provider-example"
        assert write.url.params["expected_db_version"] == "7"
        assert set(payload) == {"backend_type", "backend_config"}


@pytest.mark.parametrize("api", list(ProviderConnectionAPI))
@pytest.mark.parametrize("auth", [None, "X-Api-Key: <auth_secret>"])
def test_selected_auth_clears_or_replaces_without_losing_other_settings(api, auth):
    platform = Platform(api)
    setup._register_provider_interactive(
        platform.clients(),
        provider_name="openai",
        host_url="https://new.example",
        api_key=None,
        workspace="default",
        auth_header_format=auth,
    )
    assert len(platform.writes()) == 1
    payload = json.loads(platform.writes()[0].content)
    connection = payload if api == ProviderConnectionAPI.LEGACY_PUT else payload["backend_config"]
    assert connection.get("api_key_secret_name") is None
    assert connection.get("auth_header_format") == (
        auth.replace("<auth_secret>", "{{ auth_secret }}") if auth and api == ProviderConnectionAPI.LEGACY_PUT else auth
    )
    if auth:
        assert payload.get("required_extra_headers") is None
    elif api != ProviderConnectionAPI.NESTED_PATCH:
        assert payload["required_extra_headers"] == EXISTING_PROVIDER["required_extra_headers"]


@pytest.mark.parametrize("path", ["/cluster-info", "/openapi.json", PROVIDERS + "/openai"])
@pytest.mark.parametrize("failure", [401, 403, 500, httpx.ConnectError("offline")])
def test_failed_preflight_never_mutates_secret_or_provider(path, failure):
    platform = Platform(ProviderConnectionAPI.NESTED_PATCH)
    if path == "/cluster-info":
        platform.failures["/openapi.json"] = 404  # Only then does setup need the platform version.
    platform.failures[path] = failure
    with pytest.raises((NemoHTTPError, NemoTransportError)):
        setup._register_provider_interactive(
            platform.clients(),
            provider_name="openai",
            host_url="https://new.example",
            api_key="new-secret",
            workspace="default",
        )
    assert platform.writes() == []


@pytest.mark.parametrize(
    "version,allowed",
    [
        ("0.11.1", True),
        ("v0.12.0", True),
        ("0.13.0", False),
        ("0.12.0rc1", False),
        ("dev", False),
        ("0.0.0", False),
        (None, False),
    ],
)
def test_only_known_stable_legacy_versions_allow_absent_openapi(version, allowed):
    platform = Platform(ProviderConnectionAPI.LEGACY_PUT, version)
    platform.failures["/openapi.json"] = 404
    if allowed:
        assert (
            prepare_provider_write(platform.clients().models, "openai", "default").api
            == ProviderConnectionAPI.LEGACY_PUT
        )
    else:
        with pytest.raises(ValueError, match="Cannot determine"):
            prepare_provider_write(platform.clients().models, "openai", "default")
    assert platform.writes() == []


@pytest.mark.parametrize(
    "bad_document",
    [
        {},
        {"paths": {}},
        {"paths": {PATH: {"post": {}}}},
        "not a schema",
    ],
)
def test_malformed_openapi_never_guesses_legacy(bad_document):
    platform = Platform(ProviderConnectionAPI.LEGACY_PUT, "0.11.1")
    platform.document = bad_document
    with pytest.raises((ValueError, NemoResponseValidationError)):
        setup._register_provider_interactive(
            platform.clients(),
            provider_name="openai",
            host_url="https://new.example",
            api_key="new-secret",
            workspace="default",
        )
    assert platform.writes() == []


def test_no_provider_selected_does_not_probe():
    platform = Platform(ProviderConnectionAPI.NESTED_PATCH)
    assert setup._auto_setup(platform.clients(), "default") is None
    assert platform.requests == []


def test_write_failure_never_falls_back_after_secret_mutation():
    platform = Platform(ProviderConnectionAPI.NESTED_PATCH)
    original = platform.__call__

    def fail_patch(request):
        if request.method == "PATCH" and request.url.path.startswith(PROVIDERS):
            platform.requests.append(request)
            return httpx.Response(405)
        return original(request)

    clients = platform.clients()
    client = ModelsClient(
        base_url="https://platform.example",
        http_client=httpx.Client(transport=httpx.MockTransport(fail_patch)),
        default_headers={"Authorization": "Bearer platform-test-token", "X-Client-Header": "preserved"},
    )
    clients = SetupClients(client, clients.secrets, clients.gateway)
    with pytest.raises(NemoHTTPError):
        setup._register_provider_interactive(
            clients, provider_name="openai", host_url="https://new.example", api_key="new-secret", workspace="default"
        )
    assert [r.method for r in platform.writes()] == ["PATCH", "PATCH"]


@pytest.mark.parametrize("selected", ["auth", "headers"])
@pytest.mark.parametrize("existing", [False, True])
def test_unsupported_selected_fields_fail_before_secret_mutation(selected, existing):
    platform = Platform(ProviderConnectionAPI.LEGACY_PUT, existing=existing)
    method, path = ("put", PATH + "/{name}") if existing else ("post", PATH)
    schema = platform.document["paths"][path][method]["requestBody"]["content"]["application/json"]["schema"]
    schema["properties"].pop("auth_header_format" if selected == "auth" else "default_extra_headers")
    with pytest.raises(ValueError, match="Server does not support"):
        setup._register_provider_interactive(
            platform.clients(),
            provider_name="openai",
            host_url="https://new.example",
            api_key="new-secret",
            workspace="default",
            auth_header_format="X-Key: <auth_secret>" if selected == "auth" else None,
            default_extra_headers={"X-Version": "1"} if selected == "headers" else None,
        )
    assert platform.writes() == []


@pytest.mark.parametrize("ref", ["https://untrusted.example/schema", "#/components/schemas/Loop"])
def test_schema_refs_never_make_network_requests_or_loop(ref):
    platform = Platform(ProviderConnectionAPI.NESTED_PATCH)
    platform.document["components"]["schemas"]["Loop"] = {"$ref": ref}
    platform.document["paths"][PATH]["post"]["requestBody"]["content"]["application/json"]["schema"] = {"$ref": ref}
    with pytest.raises(ValueError, match="Cannot determine"):
        prepare_provider_write(platform.clients().models, "openai", "default")
    assert [r.url.path for r in platform.requests] == ["/openapi.json"]


def test_probe_keeps_client_auth_routing_and_transport():
    platform = Platform(ProviderConnectionAPI.NESTED_PATCH)
    token_provider = Mock()
    token_provider.get_access_token.return_value = "platform-test-token"
    transport = httpx.MockTransport(platform)
    with httpx.Client(transport=transport, verify=True) as http_client:
        client = ModelsClient(
            base_url="https://platform.example",
            http_client=http_client,
            auth=token_provider,
            default_headers={"X-Client-Header": "preserved"},
            url_resolver=lambda url: url.replace("https://platform.example", "https://routed.example"),
        )
        assert prepare_provider_write(client, "openai", "default").api == ProviderConnectionAPI.NESTED_PATCH
        assert token_provider.get_access_token.call_count == 2
        assert all(r.url.host == "routed.example" for r in platform.requests)
        assert platform.requests[0].extensions["timeout"]["read"] == 10.0
        assert not http_client.is_closed


def test_cancelled_provider_selection_does_not_probe(monkeypatch):
    platform = Platform(ProviderConnectionAPI.NESTED_PATCH)
    monkeypatch.setattr(setup, "_interactive_collect_provider", Mock(side_effect=setup.UserCancelled))
    with pytest.raises(setup.typer.Exit):
        setup._run_interactive_mode(Mock(), platform.clients(), "default", "https://platform.example", False)
    assert platform.requests == []


def test_rejected_provider_key_does_not_probe(monkeypatch):
    platform = Platform(ProviderConnectionAPI.NESTED_PATCH)
    monkeypatch.setenv("OPENAI_API_KEY", "rejected-synthetic-key")
    monkeypatch.setattr(
        setup, "_validate_api_key", lambda *a, **kw: setup.KeyValidationResult(setup.KeyValidationStatus.REJECTED)
    )
    with pytest.raises(setup.typer.Exit):
        setup._auto_setup(platform.clients(), "default")
    assert platform.requests == []


def test_published_normalized_schema_is_supported():
    # Same normalization that produces shipped OpenAPI and web client contracts.
    from nhx.common.api.utils import _anyof_null_visitor, _walk_spec

    platform = Platform(ProviderConnectionAPI.NESTED_PATCH)
    _walk_spec(platform.document, _anyof_null_visitor)
    assert (
        prepare_provider_write(platform.clients().models, "openai", "default").api == ProviderConnectionAPI.NESTED_PATCH
    )


def test_matching_field_names_without_http_schema_do_not_select_legacy():
    platform = Platform(ProviderConnectionAPI.LEGACY_PUT)
    schema = platform.document["paths"][PATH]["post"]["requestBody"]["content"]["application/json"]["schema"]
    schema["properties"]["host_url"] = {"type": "null"}
    with pytest.raises(ValueError, match="Cannot determine"):
        prepare_provider_write(platform.clients().models, "openai", "default")
    assert platform.writes() == []


@pytest.mark.parametrize("path", ["/cluster-info", "/openapi.json"])
def test_invalid_json_never_starts_registration(path):
    platform = Platform(ProviderConnectionAPI.NESTED_PATCH)
    if path == "/cluster-info":
        platform.failures["/openapi.json"] = 404

    def respond(request):
        if request.url.path == path:
            platform.requests.append(request)
            return httpx.Response(200, content=b"not json")
        return platform(request)

    clients = platform.clients()
    models = ModelsClient(
        base_url="https://platform.example",
        http_client=httpx.Client(transport=httpx.MockTransport(respond)),
        default_headers={"Authorization": "Bearer platform-test-token", "X-Client-Header": "preserved"},
    )
    with pytest.raises(NemoResponseValidationError):
        setup._register_provider_interactive(
            SetupClients(models, clients.secrets, clients.gateway),
            provider_name="openai",
            host_url="https://new.example",
            api_key="new-key",
            workspace="default",
        )
    assert platform.writes() == []


def test_setup_rejects_id_patch_preflight_without_revision():
    platform = Platform(ProviderConnectionAPI.NESTED_PATCH)
    del platform.provider["db_version"]
    with pytest.raises(ValueError, match="missing its ID or revision"):
        setup._register_provider_interactive(
            platform.clients(),
            provider_name="openai",
            host_url="https://api.openai.com/v1",
            api_key="synthetic-provider-key",
            workspace="default",
        )
    assert not platform.writes()
