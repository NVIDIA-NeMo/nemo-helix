# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import json
import os
from collections.abc import Generator
from contextlib import AbstractContextManager, contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from nemo_evals.jobs import gym_submission
from nemo_evals.jobs.agent_compiler import _sandbox_plan
from nemo_evals.jobs.agent_spec import GYM_POLICY_HYDRA_KEYS, GymAgentSource, GymRunnerTarget, RegisteredAgentSource
from nemo_evals.jobs.gateway_agents import GATEWAY_PLACEHOLDER_KEY
from nemo_evals.jobs.gateway_models import check_gateway_model, gateway_model_openai_route
from nemo_evals.jobs.gym_credentials import (
    ACCESS_KEY_SCOPE,
    API_KEY_ENV_PREFIX,
    KEY_LIFETIME_MARGIN_SEC,
    UNBOUNDED_RUN_KEY_LIFETIME_SEC,
    GymGatewayAccess,
    colocated_gym_gateway_origin,
    gym_gateway_access,
    gym_policy_params_for_gateway_model,
    key_lifetime_seconds,
)
from nemo_evals.jobs.gym_sandbox import SandboxUnavailableError
from nemo_helix_plugin.auth import is_service_identity_id
from nemo_helix_plugin.client.client import AsyncNemoClient, NemoClient
from nemo_helix_plugin.job_context import JobContext, StoragePaths
from nemo_helix_plugin.jobs.exceptions import HelixJobCompilationError
from nhx_evals_sdk.agent_eval.runtimes.gym import GymRuntimeConfig
from nhx_evals_sdk.values import ModelRef

_ACCESS_KEYS = "/apis/auth/v2/access-keys"
_CREDENTIALS = "nemo_evals.jobs.gym_credentials"
_GATEWAY_MODELS = "nemo_evals.jobs.gateway_models"
_GATEWAY_MODEL = ModelRef("ws/my-model")
_ORIGIN = "http://nemo-helix-api:8080"
_ACCESS = GymGatewayAccess(origin=_ORIGIN, api_key_env=f"{API_KEY_ENV_PREFIX}test")


def _gym_target(**overrides: object) -> GymRunnerTarget:
    base: dict[str, object] = {
        "source": GymAgentSource(component="simple_agent", config="simple_agent.yaml"),
        "resources_server": "mcqa",
    }
    base.update(overrides)
    return GymRunnerTarget.model_validate(base)


def _job_context(tmp_path: Path) -> JobContext:
    return JobContext(
        workspace="ws",
        storage=StoragePaths(ephemeral=tmp_path, persistent=tmp_path),
        results=SimpleNamespace(),  # ty: ignore[invalid-argument-type]
    )


def _api_key_envs() -> set[str]:
    return {name for name in os.environ if name.startswith(API_KEY_ENV_PREFIX)}


@pytest.fixture
def nemo_client() -> MagicMock:
    client = MagicMock(spec=NemoClient)
    client.base_url = _ORIGIN
    return client


@pytest.fixture
def resolver() -> Generator[MagicMock]:
    resolver = MagicMock()
    resolver.resolve_model = AsyncMock()
    with (
        patch(f"{_GATEWAY_MODELS}.client_from_platform", return_value=MagicMock()),
        patch(f"{_GATEWAY_MODELS}.HelixMetricModelResolver", return_value=resolver),
    ):
        yield resolver


def _auth(*, enabled: bool) -> AbstractContextManager[object]:
    return patch(f"{_CREDENTIALS}.discover_nhx_config", return_value=SimpleNamespace(auth_enabled=enabled))


@contextmanager
def _platform_auth(*, keys_enabled: bool = True, submitter: object = None) -> Generator[None]:
    with (
        patch(f"{_GATEWAY_MODELS}.platform_auth_enabled", return_value=True),
        patch(f"{_GATEWAY_MODELS}.platform_access_keys_enabled", return_value=keys_enabled),
        patch(f"{_GATEWAY_MODELS}.current_auth_context", return_value=submitter),
    ):
        yield


def test_gym_target_gateway_model_omitted_when_none() -> None:
    assert "gateway_model" not in _gym_target().model_dump(mode="json")


def test_gym_target_gateway_model_round_trips() -> None:
    target = _gym_target(gateway_model=_GATEWAY_MODEL)
    assert target.gateway_model == _GATEWAY_MODEL
    assert target.model_dump(mode="json")["gateway_model"] == "ws/my-model"


def test_gym_target_gateway_model_rejects_registered_agent() -> None:
    with pytest.raises(ValueError, match="registered `agent`"):
        GymRunnerTarget(
            source=RegisteredAgentSource(agent="ws/my-agent"),
            resources_server="mcqa",
            gateway_model=_GATEWAY_MODEL,
        )


@pytest.mark.parametrize("key", sorted(GYM_POLICY_HYDRA_KEYS))
def test_gym_target_gateway_model_rejects_conflicting_hydra_params(key: str) -> None:
    with pytest.raises(ValueError, match="conflict with `gateway_model`"):
        _gym_target(gateway_model=_GATEWAY_MODEL, hydra_params={key: "x"})


def test_sandbox_plan_rejects_gateway_model_as_a_compilation_error() -> None:
    """The Jobs API answers a HelixJobCompilationError with 422; any other exception surfaces as 500."""
    spec = MagicMock(target=_gym_target(gateway_model=_GATEWAY_MODEL))
    with (
        patch("nemo_evals.jobs.agent_compiler.resolve_sandbox_plan", return_value=MagicMock()),
        pytest.raises(HelixJobCompilationError, match="sandboxed Gym"),
    ):
        _sandbox_plan(spec, profile="default")


def test_sandboxed_runtime_refuses_gateway_model(tmp_path: Path) -> None:
    with (
        patch.object(gym_submission, "sandbox_plan_from_environment", return_value=MagicMock()),
        pytest.raises(SandboxUnavailableError, match="gateway_model"),
    ):
        gym_submission.gym_runtime_target(
            _gym_target(gateway_model=_GATEWAY_MODEL), _job_context(tmp_path), gateway=_ACCESS
        )


@pytest.mark.asyncio
async def test_check_gateway_model_gym_requires_access_keys_when_auth_enabled() -> None:
    with _platform_auth(keys_enabled=False), pytest.raises(ValueError, match="auth.access_keys.enabled"):
        await check_gateway_model(_gym_target(gateway_model=_GATEWAY_MODEL), async_sdk=MagicMock(), authorize=None)


@pytest.mark.asyncio
@pytest.mark.parametrize("principal", ["service-account:ci-bot", "service:evals"])
async def test_check_gateway_model_gym_refuses_service_identity_submitters(principal: str) -> None:
    submitter = SimpleNamespace(principal_id=principal, principal_on_behalf_of=None)
    with _platform_auth(submitter=submitter), pytest.raises(ValueError, match="cannot mint"):
        await check_gateway_model(_gym_target(gateway_model=_GATEWAY_MODEL), async_sdk=MagicMock(), authorize=None)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "submitter",
    [
        None,
        SimpleNamespace(principal_id="user@example.com", principal_on_behalf_of=None),
        SimpleNamespace(principal_id="service:evals", principal_on_behalf_of="user@example.com"),
    ],
    ids=["no-context", "user", "service-acting-for-user"],
)
async def test_check_gateway_model_gym_resolves_model_for_user_submitters(
    resolver: MagicMock, submitter: object
) -> None:
    with _platform_auth(submitter=submitter):
        await check_gateway_model(_gym_target(gateway_model=_GATEWAY_MODEL), async_sdk=MagicMock(), authorize=None)
    resolver.resolve_model.assert_awaited_once_with(_GATEWAY_MODEL)


@pytest.mark.asyncio
async def test_check_gateway_model_gym_allows_auth_disabled(resolver: MagicMock) -> None:
    with patch(f"{_GATEWAY_MODELS}.platform_auth_enabled", return_value=False):
        await check_gateway_model(_gym_target(gateway_model=_GATEWAY_MODEL), async_sdk=MagicMock(), authorize=None)
    resolver.resolve_model.assert_awaited_once_with(_GATEWAY_MODEL)


@pytest.mark.parametrize(
    ("principal", "expected"),
    [
        ("service-account:ci-bot", True),
        ("service:evals", True),
        ("service-account:", False),
        ("user@example.com", False),
    ],
)
def test_is_service_identity_id(principal: str, expected: bool) -> None:
    assert is_service_identity_id(principal) is expected


def test_colocated_gym_gateway_origin_prefers_internal_and_preserves_localhost(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("NEMO_INTERNAL_BASE_URL", raising=False)
    monkeypatch.delenv("NHX_INTERNAL_BASE_URL", raising=False)
    client = MagicMock(spec=NemoClient)
    client.base_url = "http://localhost:8080/"
    assert colocated_gym_gateway_origin(client) == "http://localhost:8080"

    monkeypatch.setenv("NHX_INTERNAL_BASE_URL", f"{_ORIGIN}/")
    assert colocated_gym_gateway_origin(client) == _ORIGIN


@pytest.mark.parametrize(
    ("model", "route", "model_name"),
    [
        ("ws/my-model", "/apis/inference-gateway/v2/workspaces/ws/model/my-model/-/v1", "my-model"),
        (
            "ws/base&adapters/ws/lora",
            "/apis/inference-gateway/v2/workspaces/ws/openai/-/v1",
            "ws/base&adapters/ws/lora",
        ),
    ],
    ids=["model-entity", "adapter"],
)
def test_gateway_model_openai_route_and_gym_policy_params(model: str, route: str, model_name: str) -> None:
    assert gateway_model_openai_route(ModelRef(model), origin=_ORIGIN) == (f"{_ORIGIN}{route}", model_name)
    assert gym_policy_params_for_gateway_model(ModelRef(model), _ACCESS) == {
        "policy_base_url": f"{_ORIGIN}{route}",
        "policy_model_name": model_name,
        "policy_api_key": f"${{oc.env:{_ACCESS.api_key_env}}}",
    }


def test_key_lifetime_covers_bounded_run_and_defaults_for_unbounded_run() -> None:
    bounded = _gym_target(startup_timeout_s=600, collection_timeout_s=1800.5, shutdown_grace_s=30)
    assert key_lifetime_seconds(bounded) == 600 + 1801 + 60 + KEY_LIFETIME_MARGIN_SEC
    assert key_lifetime_seconds(_gym_target()) == UNBOUNDED_RUN_KEY_LIFETIME_SEC


def _colocated_runtime_config(
    target: GymRunnerTarget, tmp_path: Path, *, gateway: GymGatewayAccess | None
) -> GymRuntimeConfig:
    with (
        patch.object(gym_submission, "sandbox_plan_from_environment", return_value=None),
        patch.object(gym_submission, "GymAgentTaskRunner") as runner_cls,
    ):
        gym_submission.gym_runtime_target(target, _job_context(tmp_path), gateway=gateway)
    return runner_cls.call_args.kwargs["config"]


def test_gym_runtime_target_merges_gateway_policy_params(tmp_path: Path) -> None:
    target = _gym_target(gateway_model=_GATEWAY_MODEL, hydra_params={"math_with_judge": {"x": 1}})
    config = _colocated_runtime_config(target, tmp_path, gateway=_ACCESS)
    assert config.hydra_params == {
        "math_with_judge": {"x": 1},
        **gym_policy_params_for_gateway_model(_GATEWAY_MODEL, _ACCESS),
    }
    assert target.hydra_params == {"math_with_judge": {"x": 1}}


def test_gym_runtime_target_requires_gateway_access_for_gateway_model(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="`gateway` access is required"):
        _colocated_runtime_config(_gym_target(gateway_model=_GATEWAY_MODEL), tmp_path, gateway=None)


def test_gym_gateway_access_auth_disabled_uses_placeholder(nemo_client: MagicMock) -> None:
    with _auth(enabled=False), patch(f"{_CREDENTIALS}._create_key_sync") as create_mock:
        with gym_gateway_access(nemo_client, _gym_target(), run_id="run-1") as access:
            assert access.origin == _ORIGIN
            assert os.environ[access.api_key_env] == GATEWAY_PLACEHOLDER_KEY
        assert access.api_key_env not in os.environ
        create_mock.assert_not_called()


def test_gym_gateway_access_uses_a_distinct_variable_per_job(nemo_client: MagicMock) -> None:
    with (
        _auth(enabled=False),
        gym_gateway_access(nemo_client, _gym_target(), run_id="run-1") as first,
        gym_gateway_access(nemo_client, _gym_target(), run_id="run-2") as second,
    ):
        assert first.api_key_env != second.api_key_env
        assert {first.api_key_env, second.api_key_env} <= _api_key_envs()
    assert not _api_key_envs()


def test_gym_gateway_access_mints_and_revokes(nemo_client: MagicMock) -> None:
    target = _gym_target(collection_timeout_s=600)
    with (
        _auth(enabled=True),
        patch(f"{_CREDENTIALS}._create_key_sync", return_value=("jti-1", "tok-1")) as create_mock,
        patch(f"{_CREDENTIALS}._revoke_key_sync") as revoke_mock,
    ):
        with gym_gateway_access(nemo_client, target, run_id="run-1") as access:
            assert os.environ[access.api_key_env] == "tok-1"
        assert access.api_key_env not in os.environ
        body = create_mock.call_args.args[1]
        assert body.scope == [ACCESS_KEY_SCOPE]
        assert body.expires_in_seconds == key_lifetime_seconds(target)
        revoke_mock.assert_called_once_with(nemo_client, "jti-1")


def test_gym_gateway_access_async_client_mints_and_revokes_over_http() -> None:
    seen: list[httpx.Request] = []

    def platform(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.method == "POST" and request.url.path == _ACCESS_KEYS:
            return httpx.Response(
                200,
                json={
                    "jti": "ak_1",
                    "principal": "user@example.com",
                    "status": "ACTIVE",
                    "issuer": "nemo",
                    "audiences": ["nemo"],
                    "scope": ["inference"],
                    "created_at": "2026-10-26T12:00:00Z",
                    "token": "minted-token",
                    "token_type": "Bearer",
                },
            )
        if request.method == "DELETE" and request.url.path == f"{_ACCESS_KEYS}/ak_1":
            return httpx.Response(200, json={"jti": "ak_1", "revoked": True})
        return httpx.Response(500, json={"detail": "unexpected"})

    client = AsyncNemoClient(base_url="http://platform.test")
    with (
        _auth(enabled=True),
        patch(
            f"{_CREDENTIALS}._loop_local_http_client",
            side_effect=lambda _client: httpx.AsyncClient(transport=httpx.MockTransport(platform)),
        ),
    ):
        with gym_gateway_access(client, _gym_target(), run_id="run-3") as access:
            assert os.environ[access.api_key_env] == "minted-token"
    assert access.api_key_env not in os.environ
    minted = json.loads(seen[0].content)
    assert minted["scope"] == [ACCESS_KEY_SCOPE]
    assert minted["name"] == "nemo-evals-gym run-3"
    assert minted["expires_in_seconds"] == UNBOUNDED_RUN_KEY_LIFETIME_SEC
    assert [(r.method, r.url.path) for r in seen] == [("POST", _ACCESS_KEYS), ("DELETE", f"{_ACCESS_KEYS}/ak_1")]


def test_gym_gateway_access_cleans_up_on_sigterm_when_revoke_fails(nemo_client: MagicMock) -> None:
    with (
        _auth(enabled=True),
        patch(f"{_CREDENTIALS}._create_key_sync", return_value=("jti-2", "tok-2")),
        patch(f"{_CREDENTIALS}._revoke_key_sync", side_effect=RuntimeError("network down")) as revoke_mock,
        pytest.raises(SystemExit),
        gym_gateway_access(nemo_client, _gym_target(), run_id="run-2"),
    ):
        raise SystemExit(143)
    assert not _api_key_envs()
    revoke_mock.assert_called_once_with(nemo_client, "jti-2")
