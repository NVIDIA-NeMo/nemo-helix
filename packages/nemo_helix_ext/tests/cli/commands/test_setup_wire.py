# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Wire-level tests for the ``nemo setup`` platform calls against scripted typed clients.

Each test drives the real setup helpers with a ``SetupClients`` bundle whose
``NemoClient`` transport records the HTTP requests, so the assertions pin the
exact method, path, and JSON body setup sends for secrets, providers, model
discovery, and the gateway probe.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, field
from unittest.mock import patch

import httpx
import pytest
from nemo_helix_ext.cli.commands.setup import (
    KeyValidationResult,
    KeyValidationStatus,
    ModelPair,
    SetupClients,
    _auto_setup,
    _create_provider,
    _get_all_model_choices,
    _get_all_model_entity_ids,
    _register_provider_interactive,
    _run_interactive_mode,
    _select_usable_model_pair,
    _update_provider,
    _wait_for_models,
)
from nemo_helix_ext.cli.commands.setup_provider_connection import ProviderConnectionAPI, ProviderWritePlan
from nemo_helix_ext.cli.core.context import CLIContext
from nemo_helix_ext.cli.telemetry.events import TaskStatusEnum
from nemo_helix_plugin.client.client import NemoClient
from nemo_helix_plugin.client.errors import NotFoundError
from nemo_helix_plugin.inference_gateway.client import InferenceGatewayClient
from nemo_helix_plugin.models.client import ModelsClient
from nemo_helix_plugin.models.types import ModelProvider
from nemo_helix_plugin.secrets.client import SecretsClient
from pydantic import ValidationError

SETUP_MOD = "nemo_helix_ext.cli.commands.setup"

SECRETS_BASE = "/apis/secrets/v2/workspaces/default/secrets"
PROVIDERS_BASE = "/apis/models/v2/workspaces/default/providers"
PROBE_PATH = "/apis/inference-gateway/v2/workspaces/default/openai/-/v1/chat/completions"

SECRET = {
    "name": "openai-api-key",
    "workspace": "default",
    "created_at": "2026-01-01T00:00:00Z",
    "updated_at": "2026-01-01T00:00:00Z",
}


def provider_json(name: str, host_url: str, *, served: Sequence[str] = (), status: str = "READY") -> dict:
    return {
        "name": name,
        "id": f"id-{name}",
        "db_version": 3,
        "workspace": "default",
        "host_url": host_url,
        "status": status,
        "status_message": "",
        "served_models": [{"model_entity_id": entity_id, "served_model_name": entity_id} for entity_id in served],
        "created_at": "2026-01-01T00:00:00Z",
        "updated_at": "2026-01-01T00:00:00Z",
    }


def provider_page(providers: list[dict], *, page: int = 1, total_pages: int = 1) -> dict:
    return {
        "data": providers,
        "pagination": {
            "page": page,
            "page_size": 10,
            "current_page_size": len(providers),
            "total_pages": total_pages,
            "total_results": len(providers) * total_pages,
        },
    }


Outcome = httpx.Response | Exception


@dataclass
class Recorder:
    """Records requests and answers each with the next scripted response (or raises it)."""

    responses: list[Outcome]
    requests: list[httpx.Request] = field(default_factory=list)

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if not self.responses:
            raise AssertionError(f"unexpected request {request.method} {request.url}")
        outcome = self.responses.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    @property
    def last(self) -> httpx.Request:
        return self.requests[-1]

    def calls(self) -> list[tuple[str, str]]:
        # raw_path keeps percent-encoding, so the assertions see the wire form of the path.
        return [(request.method, request.url.raw_path.decode().split("?", 1)[0]) for request in self.requests]


def make_clients(recorder: Callable[[httpx.Request], httpx.Response]) -> SetupClients:
    """Build the typed-client bundle exactly as ``setup_command`` does, over a recording transport."""
    return make_context_and_clients(recorder)[1]


def make_context_and_clients(
    recorder: Callable[[httpx.Request], httpx.Response],
) -> tuple[CLIContext, SetupClients]:
    """Build the CLI context and typed-client bundle over one recording transport."""
    client = NemoClient(
        base_url="http://test",
        workspace="default",
        http_client=httpx.Client(transport=httpx.MockTransport(recorder)),
    )
    state = CLIContext(overrides={"base_url": "http://test"}, _client=client)
    return state, SetupClients.from_context(state)


def body_of(request: httpx.Request) -> dict:
    return json.loads(request.content)


@pytest.fixture(autouse=True)
def _quiet(monkeypatch: pytest.MonkeyPatch, tmp_path) -> Iterator[None]:
    # Negotiation is covered against real schemas/transports in
    # test_setup_provider_connection.py. Keep these scripts focused on resource calls.
    def prepare(client, name, workspace, **kwargs):
        try:
            existing = client.get_provider(name=name, workspace=workspace).data()
        except NotFoundError:
            existing = None
        return ProviderWritePlan(ProviderConnectionAPI.NESTED_PATCH, existing)

    monkeypatch.setattr(f"{SETUP_MOD}.prepare_provider_write", prepare)
    config_file = tmp_path / "config.yaml"
    config_file.touch()
    monkeypatch.setenv("NHX_CONFIG_FILE", str(config_file))
    monkeypatch.delenv("NHX_ACCESS_TOKEN", raising=False)
    pauses: list[float] = []

    with (
        patch("nemo_helix_ext.cli.telemetry.emit.emit_event"),
        patch(f"{SETUP_MOD}._pause", side_effect=pauses.append),
        patch(f"{SETUP_MOD}.monotonic", side_effect=lambda: sum(pauses)),
        patch(f"{SETUP_MOD}.wall_time", side_effect=lambda: sum(pauses)),
        patch(f"{SETUP_MOD}._validate_api_key", return_value=KeyValidationResult(status=KeyValidationStatus.VALID)),
    ):
        yield


def test_setup_clients_share_the_cli_client_transport_and_workspace() -> None:
    recorder = Recorder([])
    clients = make_clients(recorder)

    assert isinstance(clients.models, ModelsClient)
    assert isinstance(clients.secrets, SecretsClient)
    assert isinstance(clients.gateway, InferenceGatewayClient)
    assert {c.base_url for c in (clients.models, clients.secrets, clients.gateway)} == {"http://test"}
    assert {c.workspace for c in (clients.models, clients.secrets, clients.gateway)} == {"default"}


class TestAutoSetupWire:
    def test_fresh_install_creates_secret_then_provider(self) -> None:
        recorder = Recorder(
            [
                httpx.Response(404, json={"detail": "not found"}),  # GET provider
                httpx.Response(404, json={"detail": "not found"}),  # GET secret
                httpx.Response(201, json=SECRET),  # POST secret
                httpx.Response(201, json=provider_json("openai", "https://api.openai.com/v1")),  # POST provider
            ]
        )
        clients = make_clients(recorder)

        with patch.dict("os.environ", {"OPENAI_API_KEY": "sk-test"}, clear=True):
            assert _auto_setup(clients, "default") == "openai"

        assert recorder.calls() == [
            ("GET", f"{PROVIDERS_BASE}/openai"),
            ("GET", f"{SECRETS_BASE}/openai-api-key"),
            ("POST", SECRETS_BASE),
            ("POST", PROVIDERS_BASE),
        ]
        assert body_of(recorder.requests[2]) == {"name": "openai-api-key", "value": "sk-test"}
        assert body_of(recorder.requests[3]) == {
            "name": "openai",
            "backend_type": "generic_http",
            "backend_config": {
                "host_url": "https://api.openai.com/v1",
                "api_key_secret_name": "openai-api-key",
            },
        }

    def test_existing_provider_is_patched_with_auth_template(self) -> None:
        recorder = Recorder(
            [
                httpx.Response(200, json=provider_json("anthropic", "https://api.anthropic.com")),  # GET provider
                httpx.Response(200, json={**SECRET, "name": "anthropic-api-key"}),  # GET secret
                httpx.Response(200, json={**SECRET, "name": "anthropic-api-key"}),  # PATCH secret
                httpx.Response(200, json=provider_json("anthropic", "https://api.anthropic.com")),  # PATCH provider
            ]
        )
        clients = make_clients(recorder)

        with patch.dict("os.environ", {"ANTHROPIC_API_KEY": "sk-ant"}, clear=True):
            assert _auto_setup(clients, "default") == "anthropic"

        assert recorder.calls() == [
            ("GET", f"{PROVIDERS_BASE}/anthropic"),
            ("GET", f"{SECRETS_BASE}/anthropic-api-key"),
            ("PATCH", f"{SECRETS_BASE}/anthropic-api-key"),
            ("PATCH", f"{PROVIDERS_BASE}/by-id/id-anthropic"),
        ]
        assert body_of(recorder.requests[2]) == {"value": "sk-ant"}
        # The legacy required_extra_headers auth path is explicitly cleared as JSON null.
        assert body_of(recorder.requests[3]) == {
            "backend_type": "generic_http",
            "backend_config": {
                "host_url": "https://api.anthropic.com",
                "api_key_secret_name": "anthropic-api-key",
                "auth_header_format": "X-Api-Key: <auth_secret>",
            },
            "required_extra_headers": None,
            "default_extra_headers": {"anthropic-version": "2023-06-01"},
        }

    def test_secret_value_never_leaves_in_provider_body(self) -> None:
        recorder = Recorder(
            [
                httpx.Response(404, json={"detail": "not found"}),
                httpx.Response(404, json={"detail": "not found"}),
                httpx.Response(201, json={**SECRET, "name": "openrouter-api-key"}),
                httpx.Response(201, json=provider_json("openrouter", "https://openrouter.ai/api/v1")),
            ]
        )
        clients = make_clients(recorder)

        with patch.dict("os.environ", {"OPENROUTER_API_KEY": "sk-or-secret"}, clear=True):
            _auto_setup(clients, "default")

        assert b"sk-or-secret" not in recorder.requests[3].content


class TestSampleSetupWire:
    @pytest.mark.parametrize(
        ("sample_status", "http_status", "expected_message"),
        [("created", 201, "Created sample workspace"), ("already_exists", 200, "Found existing sample workspace")],
    )
    def test_complete_sample_path_calls_agents_api_and_uses_returned_workspace(
        self, sample_status: str, http_status: int, expected_message: str
    ) -> None:
        created = sample_status == "created"
        workspace = "sample-uuid123"
        frames = [
            {
                "kind": "progress",
                "component": "workspace",
                "status": "created" if created else "existing",
                "workspace": workspace,
            },
            {
                "kind": "progress",
                "component": "agent",
                "status": "created" if created else "existing",
                "workspace": workspace,
            },
            {
                "kind": "progress",
                "component": "deployment",
                "status": "submitted" if created else "existing",
                "workspace": workspace,
            },
            {
                "kind": "progress",
                "component": "dataset",
                "status": "uploaded" if created else "existing",
                "workspace": workspace,
            },
            {
                "kind": "progress",
                "component": "evaluation_config",
                "status": "uploaded" if created else "existing",
                "workspace": workspace,
            },
            {
                "kind": "done",
                "result": {
                    "status": sample_status,
                    "workspace": workspace,
                    "studio_url": f"/studio/workspaces/{workspace}/dashboard",
                    "agent": "email-security-triage",
                    "deployment": "email-security-triage-123",
                    "deployment_status": "pending",
                },
            },
        ]
        recorder = Recorder(
            [
                httpx.Response(
                    http_status,
                    text="\n".join(json.dumps(frame) for frame in frames) + "\n",
                    headers={"content-type": "application/x-ndjson"},
                ),
                httpx.Response(
                    200,
                    json={"name": "email-security-triage-123", "agent": "email-security-triage", "status": "running"},
                ),
            ]
        )
        state, clients = make_context_and_clients(recorder)
        model_pair = ModelPair(default="default/model", fast="default/fast-model")

        with (
            patch(
                f"{SETUP_MOD}._interactive_collect_provider",
                return_value=("provider", "https://provider.example.com", None, None, None),
            ),
            patch(f"{SETUP_MOD}._register_provider_interactive"),
            patch(f"{SETUP_MOD}._wait_for_models", return_value=[model_pair.default]),
            patch(f"{SETUP_MOD}._select_model_pair", return_value=model_pair),
            patch(f"{SETUP_MOD}._save_model_pair"),
            patch(f"{SETUP_MOD}._maybe_install_skills"),
            patch(f"{SETUP_MOD}._print_setup_complete"),
            patch(f"{SETUP_MOD}._prompt_post_setup_path", return_value="sample"),
            patch(f"{SETUP_MOD}.console") as console,
        ):
            selected_path = _run_interactive_mode(
                state,
                clients,
                "default",
                "http://test",
                install_skills=False,
            )

        assert selected_path == "sample"
        assert recorder.calls() == [
            ("POST", "/apis/agents/v2/sample-agent"),
            ("GET", "/apis/agents/v2/workspaces/sample-uuid123/deployments/email-security-triage-123"),
        ]
        assert body_of(recorder.requests[0]) == {"model": model_pair.default}

        completion_panel = console.print.call_args.args[0]
        assert "http://test/studio/workspaces/sample-uuid123/dashboard" in completion_panel.renderable
        assert "nemo workspaces delete sample-uuid123" in completion_panel.renderable
        assert expected_message in " ".join(str(call) for call in console.print.call_args_list)


class TestRegisterProviderWire:
    def test_provider_without_key_sends_minimal_body(self) -> None:
        recorder = Recorder(
            [
                httpx.Response(404, json={"detail": "not found"}),  # GET provider
                httpx.Response(201, json=provider_json("ollama", "http://localhost:11434/v1")),  # POST provider
            ]
        )
        clients = make_clients(recorder)

        _register_provider_interactive(
            clients,
            provider_name="ollama",
            host_url="http://localhost:11434/v1",
            api_key=None,
            workspace="default",
        )

        assert recorder.calls() == [("GET", f"{PROVIDERS_BASE}/ollama"), ("POST", PROVIDERS_BASE)]
        assert body_of(recorder.last) == {
            "name": "ollama",
            "backend_type": "generic_http",
            "backend_config": {"host_url": "http://localhost:11434/v1"},
        }

    def test_locally_invalid_provider_name_still_emits_error_telemetry(self) -> None:
        recorder = Recorder([])  # any request would be an assertion failure
        clients = make_clients(recorder)

        with patch("nemo_helix_ext.cli.telemetry.emit.emit_event") as emit_event:
            with pytest.raises(ValidationError):
                _create_provider(
                    clients,
                    name="not a valid name",
                    host_url="http://localhost:11434/v1",
                    secret_name=None,
                    workspace="default",
                )

        statuses = [call.args[0].task_status for call in emit_event.call_args_list]
        assert statuses == [TaskStatusEnum.ERROR]
        assert recorder.requests == []

    def test_explicit_workspace_is_used_over_client_default(self) -> None:
        recorder = Recorder(
            [
                httpx.Response(404, json={"detail": "not found"}),
                httpx.Response(404, json={"detail": "not found"}),
                httpx.Response(201, json={**SECRET, "workspace": "team"}),
                httpx.Response(201, json={**provider_json("openai", "https://api.openai.com/v1"), "workspace": "team"}),
            ]
        )
        clients = make_clients(recorder)

        _register_provider_interactive(
            clients,
            provider_name="openai",
            host_url="https://api.openai.com/v1",
            api_key="sk-test",
            workspace="team",
        )

        assert recorder.calls() == [
            ("GET", "/apis/models/v2/workspaces/team/providers/openai"),
            ("GET", "/apis/secrets/v2/workspaces/team/secrets/openai-api-key"),
            ("POST", "/apis/secrets/v2/workspaces/team/secrets"),
            ("POST", "/apis/models/v2/workspaces/team/providers"),
        ]


class TestModelDiscoveryWire:
    def test_wait_for_models_polls_the_provider_by_name(self) -> None:
        recorder = Recorder(
            [
                httpx.Response(200, json=provider_json("openai", "https://api.openai.com/v1", status="CREATED")),
                httpx.Response(200, json=provider_json("openai", "https://api.openai.com/v1", served=["default/gpt"])),
            ]
        )
        clients = make_clients(recorder)

        with patch(f"{SETUP_MOD}.monotonic", side_effect=[0, 0, 0, 1, 2, 3]):
            models = _wait_for_models(clients, "openai", "default", round_seconds=30, max_rounds=1)

        assert models == ["default/gpt"]
        assert recorder.calls() == [("GET", f"{PROVIDERS_BASE}/openai")] * 2

    def test_wait_for_models_stops_on_error_status(self, capsys) -> None:
        recorder = Recorder(
            [
                httpx.Response(
                    200, json={**provider_json("bad", "https://x"), "status": "ERROR", "status_message": "boom"}
                )
            ]
        )
        clients = make_clients(recorder)

        with patch(f"{SETUP_MOD}.monotonic", side_effect=[0, 0, 0, 0]):
            assert _wait_for_models(clients, "bad", "default", round_seconds=30, max_rounds=2) == []

        assert len(recorder.requests) == 1
        assert "Provider 'bad' is in ERROR state." in capsys.readouterr().err

    def test_entity_ids_walk_every_page_and_scope_to_provider(self) -> None:
        recorder = Recorder(
            [
                httpx.Response(
                    200,
                    json=provider_page(
                        [provider_json("openai", "https://api.openai.com/v1", served=["default/gpt-4.1"])],
                        page=1,
                        total_pages=2,
                    ),
                ),
                httpx.Response(
                    200,
                    json=provider_page(
                        [provider_json("anthropic", "https://api.anthropic.com", served=["default/claude"])],
                        page=2,
                        total_pages=2,
                    ),
                ),
            ]
        )
        clients = make_clients(recorder)

        assert _get_all_model_entity_ids(clients, "default", provider_name="anthropic") == ["default/claude"]

        assert recorder.calls() == [("GET", PROVIDERS_BASE)] * 2
        assert recorder.requests[0].url.params.get("page") is None
        assert recorder.requests[1].url.params["page"] == "2"

    def test_model_choices_label_with_provider_name(self) -> None:
        recorder = Recorder(
            [
                httpx.Response(
                    200,
                    json=provider_page([provider_json("openai", "https://api.openai.com/v1", served=["default/gpt"])]),
                )
            ]
        )
        clients = make_clients(recorder)

        assert _get_all_model_choices(clients, "default") == [("default/gpt", "gpt (openai)")]


def _chat_ok() -> httpx.Response:
    return httpx.Response(200, json={"choices": [{"message": {"content": "OK"}}]})


def _tool_ok() -> httpx.Response:
    return httpx.Response(200, json={"choices": [{"message": {"tool_calls": [{"id": "call-1"}]}}]})


def _result_ok() -> httpx.Response:
    return httpx.Response(200, json={"choices": [{"message": {"content": "The code is HELIX-4417."}}]})


class TestModelProbeWire:
    def test_probe_posts_a_chat_completion_and_a_tool_round_trip_per_candidate(self) -> None:
        recorder = Recorder([_chat_ok(), _tool_ok(), _result_ok(), _chat_ok(), _tool_ok(), _result_ok()])
        clients = make_clients(recorder)
        entity_ids = ["default/nvidia-model-70b-instruct", "default/nvidia-model-8b-instruct"]

        pair = _select_usable_model_pair(clients, "default", entity_ids)

        assert pair == ModelPair(default="default/nvidia-model-70b-instruct", fast="default/nvidia-model-8b-instruct")
        assert recorder.calls() == [("POST", PROBE_PATH)] * 6
        assert body_of(recorder.requests[0]) == {
            "model": "default/nvidia-model-70b-instruct",
            "messages": [{"role": "user", "content": "Respond with 'OK'"}],
            "max_tokens": 16,
        }
        assert body_of(recorder.requests[1])["tools"][0]["function"]["name"] == "lookup_secret_code"
        assert body_of(recorder.requests[1])["model"] == "default/nvidia-model-70b-instruct"
        assert body_of(recorder.requests[2])["messages"][-2:] == [
            {"role": "assistant", "content": None, "tool_calls": [{"id": "call-1"}]},
            {"role": "tool", "tool_call_id": "call-1", "content": [{"type": "text", "text": "HELIX-4417"}]},
        ]
        assert body_of(recorder.requests[3])["model"] == "default/nvidia-model-8b-instruct"

    def test_probe_retries_a_route_404_then_accepts(self) -> None:
        recorder = Recorder(
            [
                httpx.Response(404, json={"detail": "no route"}),
                _chat_ok(),
                _tool_ok(),
                _result_ok(),
            ]
        )
        clients = make_clients(recorder)

        pair = _select_usable_model_pair(clients, "default", ["default/nvidia-model-8b-instruct"])

        assert pair == ModelPair(default="default/nvidia-model-8b-instruct", fast="default/nvidia-model-8b-instruct")
        assert recorder.calls() == [("POST", PROBE_PATH)] * 4

    def test_probe_does_not_retry_server_errors(self, capsys) -> None:
        """The probe client runs with a zero-retry policy, so a 503 costs exactly one request."""
        recorder = Recorder([httpx.Response(503, text="upstream busy")])
        clients = make_clients(recorder)

        assert _select_usable_model_pair(clients, "default", ["default/nvidia-model-8b-instruct"]) is None
        assert len(recorder.requests) == 1
        assert "Skipping nvidia-model-8b-instruct (HTTP 503)" in capsys.readouterr().err

    def test_probe_skips_a_timed_out_candidate(self, capsys) -> None:
        recorder = Recorder(
            [
                httpx.ReadTimeout("slow"),
                _chat_ok(),
                _tool_ok(),
                _result_ok(),
            ]
        )
        clients = make_clients(recorder)
        entity_ids = ["default/nvidia-model-70b-instruct", "default/nvidia-model-8b-instruct"]

        pair = _select_usable_model_pair(clients, "default", entity_ids)

        assert pair == ModelPair(default="default/nvidia-model-8b-instruct", fast="default/nvidia-model-8b-instruct")
        assert "Skipping nvidia-model-70b-instruct (timed out)" in capsys.readouterr().err

    def test_unreachable_gateway_selects_nothing(self, capsys) -> None:
        recorder = Recorder([httpx.ConnectError("refused")])
        clients = make_clients(recorder)

        assert _select_usable_model_pair(clients, "default", ["default/nvidia-model-8b-instruct"]) is None
        assert len(recorder.requests) == 1
        assert "Could not verify models" in capsys.readouterr().err


def test_setup_patch_selects_unauthenticated_connection_without_replaying_other_fields():
    recorder = Recorder([httpx.Response(200, json=provider_json("custom", "http://localhost:8000"))])
    _update_provider(
        make_clients(recorder),
        name="custom",
        host_url="http://localhost:8000",
        secret_name=None,
        workspace="default",
        plan=ProviderWritePlan(
            ProviderConnectionAPI.NESTED_PATCH,
            ModelProvider.model_validate(provider_json("custom", "https://old.example")),
        ),
    )
    assert recorder.calls() == [("PATCH", f"{PROVIDERS_BASE}/by-id/id-custom")]
    assert body_of(recorder.last) == {
        "backend_type": "generic_http",
        "backend_config": {
            "host_url": "http://localhost:8000",
            "api_key_secret_name": None,
            "auth_header_format": None,
        },
    }
