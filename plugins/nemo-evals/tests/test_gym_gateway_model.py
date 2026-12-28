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
from nemo_evals.gateway.keys import ACCESS_KEY_SCOPE
from nemo_evals.gateway.policy import ModelAccess, ModelPolicy
from nemo_evals.gateway.tokens import TOKEN_LIFETIME_SEC, TrialClaims
from nemo_evals.intake.mapping import session_id_for
from nemo_evals.jobs import gym_submission
from nemo_evals.jobs.agent_compiler import _sandbox_plan
from nemo_evals.jobs.agent_spec import GYM_POLICY_HYDRA_KEYS, GymAgentSource, GymRunnerTarget, RegisteredAgentSource
from nemo_evals.jobs.gateway_models import (
    check_gateway_model,
    colocated_gateway_origin,
    gateway_model_openai_route,
    require_reachable_models_callable,
)
from nemo_evals.jobs.gym_credentials import (
    API_KEY_ENV_PREFIX,
    GYM_JOB_TRIAL,
    GymGatewayAccess,
    colocated_gym_gateway,
    gym_gateway_key,
    gym_job_claims,
    gym_policy_params_for_gateway_model,
)
from nemo_helix_plugin.auth import is_service_identity_id
from nemo_helix_plugin.client.client import AsyncNemoClient, NemoClient
from nemo_helix_plugin.client.errors import NotFoundError
from nemo_helix_plugin.client.oidc import decode_jwt_claims
from nemo_helix_plugin.inference_middleware_models import VirtualModel
from nemo_helix_plugin.job_context import JobContext, StoragePaths
from nemo_helix_plugin.job_results import LocalJobResults
from nemo_helix_plugin.jobs.exceptions import HelixJobCompilationError
from nemo_helix_plugin.virtual_models.client import AsyncVirtualModelsClient
from nhx_evals_sdk.agent_eval.runtimes.gym import GymRuntimeConfig
from nhx_evals_sdk.values import ModelRef

_ACCESS_KEYS = "/apis/auth/v2/access-keys"
_CREDENTIALS = "nemo_evals.jobs.gym_credentials"
_GATEWAY_MODELS = "nemo_evals.jobs.gateway_models"
_GATEWAY_MODEL = ModelRef("ws/my-model")
_ORIGIN = "http://nemo-helix-api:8080"
_ACCESS = GymGatewayAccess(origin=_ORIGIN, api_key_env=f"{API_KEY_ENV_PREFIX}test")
_CLAIMS = gym_job_claims(
    run_id="run-1",
    intake_workspace="ws",
    job_attempt_id="attempt-1",
    evaluation=None,
    policy=ModelPolicy(model_access=ModelAccess.OPEN, models=("ws/my-model",)),
)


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
        results=LocalJobResults(tmp_path),
    )


def _api_key_envs() -> set[str]:
    return {name for name in os.environ if name.startswith(API_KEY_ENV_PREFIX)}


def _virtual_models(answer: object) -> MagicMock:
    """A VirtualModels client whose lookup returns a VirtualModel shaped like ``answer``, or raises it."""
    virtual_models = MagicMock()
    if isinstance(answer, BaseException):
        virtual_models.get_virtual_model = AsyncMock(side_effect=answer)
    else:
        virtual_models.get_virtual_model = AsyncMock(return_value=MagicMock(data=MagicMock(return_value=answer)))
    return virtual_models


@pytest.fixture
def virtual_model() -> dict[str, object]:
    """What the gateway model's VirtualModel lookup answers; a test may replace ``answer``."""
    return {"answer": VirtualModel(name="my-model", workspace="ws", default_model_entity="ws/my-model")}


@pytest.fixture
def resolver(virtual_model: dict[str, object]) -> Generator[MagicMock]:
    resolver = MagicMock()
    resolver.resolve_model = AsyncMock()

    def client_from_platform(_sdk: object, client_cls: type) -> MagicMock:
        return _virtual_models(virtual_model["answer"]) if client_cls is AsyncVirtualModelsClient else MagicMock()

    with (
        patch(f"{_GATEWAY_MODELS}.client_from_platform", side_effect=client_from_platform),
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


@pytest.mark.asyncio
async def test_check_gateway_model_gym_refuses_an_adapter(resolver: MagicMock) -> None:
    """A key limited to listed VirtualModels can't call an adapter, so the job would fail on its first call."""
    target = _gym_target(gateway_model=ModelRef("ws/base&adapters/ws/lora"))
    with (
        patch(f"{_GATEWAY_MODELS}.platform_auth_enabled", return_value=False),
        pytest.raises(ValueError, match="can't name a LoRA adapter"),
    ):
        await check_gateway_model(target, async_sdk=MagicMock(), authorize=None)
    resolver.resolve_model.assert_not_awaited()


@pytest.mark.asyncio
async def test_check_gateway_model_gym_refuses_a_virtual_model_that_pins_no_model(
    resolver: MagicMock, virtual_model: dict[str, object]
) -> None:
    virtual_model["answer"] = VirtualModel(name="my-model", workspace="ws")
    with patch(f"{_GATEWAY_MODELS}.platform_auth_enabled", return_value=False):
        await check_gateway_model(_gym_target(gateway_model=_GATEWAY_MODEL), async_sdk=MagicMock(), authorize=None)
        with pytest.raises(ValueError, match="sets no `default_model_entity`"):
            await require_reachable_models_callable(
                _gym_target(gateway_model=_GATEWAY_MODEL), async_sdk=MagicMock(), authorize=None
            )


@pytest.mark.asyncio
async def test_check_gateway_model_gym_leaves_a_virtual_model_not_found_yet_to_the_gateway(
    resolver: MagicMock, virtual_model: dict[str, object]
) -> None:
    virtual_model["answer"] = NotFoundError(httpx.Response(404))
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


def test_colocated_gateway_origin_prefers_internal_and_preserves_localhost(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("NEMO_INTERNAL_BASE_URL", raising=False)
    monkeypatch.delenv("NHX_INTERNAL_BASE_URL", raising=False)
    client = MagicMock(spec=NemoClient)
    client.base_url = "http://localhost:8080/"
    assert colocated_gateway_origin(client) == "http://localhost:8080"

    monkeypatch.setenv("NHX_INTERNAL_BASE_URL", f"{_ORIGIN}/")
    assert colocated_gateway_origin(client) == _ORIGIN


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


def _platform(seen: list[httpx.Request], *, revoke_status: int = 200) -> httpx.MockTransport:
    def answer(request: httpx.Request) -> httpx.Response:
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
            return httpx.Response(revoke_status, json={"jti": "ak_1", "revoked": revoke_status == 200})
        return httpx.Response(500, json={"detail": "unexpected"})

    return httpx.MockTransport(answer)


def _over(transport: httpx.MockTransport) -> AbstractContextManager[object]:
    return patch(
        f"{_CREDENTIALS}.loop_local_http_client",
        side_effect=lambda _client, **_: httpx.AsyncClient(transport=transport),
    )


def test_gym_job_claims_name_the_jobs_session_and_its_models() -> None:
    assert _CLAIMS.session == session_id_for("run-1", GYM_JOB_TRIAL)
    assert _CLAIMS.intake_workspace == "ws"
    assert _CLAIMS.job_attempt_id == "attempt-1"
    assert _CLAIMS.model_access is ModelAccess.OPEN
    assert _CLAIMS.models == ("ws/my-model",)


def test_gym_gateway_key_with_auth_off_is_an_unsigned_token_with_the_jobs_claims() -> None:
    """The gateway holds an auth-off call to a recording VirtualModel to the claims; a bare placeholder gets a 401."""
    seen: list[httpx.Request] = []
    client = AsyncNemoClient(base_url="http://platform.test")
    with _auth(enabled=False), _over(_platform(seen)), gym_gateway_key(client, _CLAIMS, run_id="run-1") as token:
        assert TrialClaims.from_token_claims(decode_jwt_claims(token)) == _CLAIMS
    assert seen == []


def test_gym_gateway_key_mints_a_key_with_the_jobs_claims_and_revokes_it() -> None:
    seen: list[httpx.Request] = []
    client = AsyncNemoClient(base_url="http://platform.test")
    with _auth(enabled=True), _over(_platform(seen)), gym_gateway_key(client, _CLAIMS, run_id="run-3") as token:
        assert token == "minted-token"
    minted = json.loads(seen[0].content)
    assert minted["scope"] == [ACCESS_KEY_SCOPE]
    assert minted["name"] == "nemo-evals-gym run-3"
    assert minted["expires_in_seconds"] == TOKEN_LIFETIME_SEC
    assert minted["service_attributes"] == _CLAIMS.service_attributes()
    assert [(r.method, r.url.path) for r in seen] == [("POST", _ACCESS_KEYS), ("DELETE", f"{_ACCESS_KEYS}/ak_1")]


def test_gym_gateway_key_revokes_on_sigterm_and_survives_a_failed_revoke() -> None:
    seen: list[httpx.Request] = []
    client = AsyncNemoClient(base_url="http://platform.test")
    with (
        _auth(enabled=True),
        _over(_platform(seen, revoke_status=503)),
        pytest.raises(SystemExit),
        gym_gateway_key(client, _CLAIMS, run_id="run-2"),
    ):
        raise SystemExit(143)
    assert [(r.method, r.url.path) for r in seen] == [("POST", _ACCESS_KEYS), ("DELETE", f"{_ACCESS_KEYS}/ak_1")]


def test_colocated_gym_gateway_exposes_the_token_in_a_variable_per_job() -> None:
    with (
        colocated_gym_gateway("tok-1", origin=_ORIGIN) as first,
        colocated_gym_gateway("tok-2", origin=_ORIGIN) as second,
    ):
        assert first.origin == _ORIGIN
        assert first.api_key_env != second.api_key_env
        assert (os.environ[first.api_key_env], os.environ[second.api_key_env]) == ("tok-1", "tok-2")
    assert not _api_key_envs()


def test_colocated_gym_gateway_removes_the_token_when_the_job_fails() -> None:
    with pytest.raises(RuntimeError), colocated_gym_gateway("tok-1", origin=_ORIGIN):
        raise RuntimeError("gym failed")
    assert not _api_key_envs()
