# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Pure-HTTP Gym workload spec builders, preflight guards, and IGW mock setup."""

from __future__ import annotations

import hashlib
import json
import logging
import re
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from urllib.parse import urlsplit, urlunsplit

from config import ConfigError, Step, Sweep, check_job_names
from nemo_helix_plugin.client.client import NemoClient
from nemo_helix_plugin.client.errors import ConflictError, NemoHTTPError, NemoTransportError, NotFoundError
from nemo_helix_plugin.inference_gateway.client import InferenceGatewayClient
from nemo_helix_plugin.inference_gateway.types import JsonBody
from nemo_helix_plugin.inference_middleware import BackendFormat
from nemo_helix_plugin.models.client import ModelsClient
from nemo_helix_plugin.models.refs import model_entity_route_openai_url
from nemo_helix_plugin.models.types import (
    CreateModelEntityRequest,
    CreateModelProviderRequest,
    ServedModelMapping,
    UpdateModelProviderStatusRequest,
)
from nemo_helix_plugin.virtual_models.client import VirtualModelsClient
from nemo_helix_plugin.virtual_models.types import CreateVirtualModelRequest
from redact import redact

log = logging.getLogger("stress")

_ENTITY_NAME_PATTERN = re.compile(r"^[a-z](?:[a-z0-9@.+_]|-[a-z0-9@.+_]){1,62}$")
_MOCK_RESPONSE_HEADER = "X-Mock-Response"
_MOCK_SERVED_MODELS_HEADER = "X-Mock-Served-Models"
_SIMPLE_AGENT_COMPONENT = "simple_agent"
_SIMPLE_AGENT_CONFIG = "responses_api_agents/simple_agent/configs/simple_agent.yaml"
_MATH_SYSTEM_PROMPT = (
    "Your task is to solve a math problem.  Make sure to put the answer (and only the answer) inside \\boxed{}."
)
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_TRANSIENT_ROUTE_STATUSES = frozenset({404, 408, 425, 429, 500, 502, 503, 504})
_PAID_SCALE_JOB_LIMIT = 10
_ROUTE_WAIT_TIMEOUT_S = 60.0
_ROUTE_POLL_INTERVAL_S = 0.5
_ROUTE_STABLE_SECONDS = 3.0


class MockModeError(RuntimeError):
    """The target platform cannot provision or serve an IGW mock provider."""


def resolve_internal_base_url(base_url: str, override: str | None, backend: str) -> str:
    """Resolve the platform base URL reachable from inside task pods/containers."""
    raw = override.strip() if override is not None else ""
    if raw:
        parsed = urlsplit(raw)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise ConfigError(f"internal_base_url {override!r} must be an http:// or https:// URL")
        return raw.rstrip("/")

    parsed = urlsplit(base_url)
    host = (parsed.hostname or "").lower()
    if host in _LOOPBACK_HOSTS:
        if backend == "docker":
            port = f":{parsed.port}" if parsed.port is not None else ""
            return urlunsplit((parsed.scheme, f"host.docker.internal{port}", parsed.path, "", "")).rstrip("/")
        if backend == "kubernetes_job":
            raise ConfigError(
                f"internal base URL is required for kubernetes_job Gym steps when base_url is loopback ({base_url!r}); "
                "pass --internal-base-url (for example http://nemo-helix-api:8080) or set internal_base_url in the sweep"
            )
    return base_url.rstrip("/")


def validate_gym_steps(
    sweep: Sweep,
    steps: Sequence[Step],
    *,
    allow_paid_scale: bool,
    base_url: str,
    backend: str,
    internal_base_url: str | None,
) -> str:
    """Validate Gym step preflight checks before opening extra workspaces or submitting jobs."""
    gym_steps = [step for step in steps if step.kind == "gym"]
    if not gym_steps:
        return base_url.rstrip("/")

    resolved_internal = resolve_internal_base_url(
        base_url,
        internal_base_url if internal_base_url is not None else sweep.internal_base_url,
        backend,
    )
    for step in gym_steps:
        check_job_names(sweep.run_key, step)
        total = step.count * step.workspaces
        if step.model_mode == "gateway_model" and total > _PAID_SCALE_JOB_LIMIT and not allow_paid_scale:
            raise ConfigError(
                f"step {step.id} submits {total} jobs against gateway_model {step.model_name!r}; "
                "pass --allow-paid-scale to confirm running more than 10 jobs against a non-mock model"
            )
        if step.model_mode == "igw_mock":
            model_name = mock_model_name(sweep.run_key, step)
            prefixed = f"{sweep.mock_prefix}{model_name}"
            if not _ENTITY_NAME_PATTERN.fullmatch(model_name):
                raise ConfigError(f"{step.id} mock model name {model_name!r} is not a valid entity name")
            if not _ENTITY_NAME_PATTERN.fullmatch(prefixed):
                raise ConfigError(
                    f"{step.id} mock provider name {prefixed!r} exceeds 63 chars or is not a valid entity name"
                )
        elif step.model_mode == "gateway_model":
            workspace, entity = resolve_gateway_model_ref("default", step.model_name)
            if not _ENTITY_NAME_PATTERN.fullmatch(workspace) or not _ENTITY_NAME_PATTERN.fullmatch(entity):
                raise ConfigError(f"{step.id} gateway model reference {step.model_name!r} is not valid")
    return resolved_internal


def mock_model_name(run_key: str, step: Step) -> str:
    """Deterministic valid model entity name for a Gym mock step."""
    if step.model_name:
        return step.model_name
    env_slug = "mcqa" if step.environment == "mcqa" else "math"
    candidate = f"mock-{run_key}-{env_slug}"
    if len(candidate) <= 50:
        return candidate
    digest = hashlib.sha256(candidate.encode("utf-8")).hexdigest()[:8]
    prefix_budget = 50 - len(digest) - len(env_slug) - 7
    trimmed_key = run_key[: max(prefix_budget, 1)].rstrip("-")
    return f"mock-{trimmed_key}-{digest}-{env_slug}"


def resolve_gateway_model_ref(default_workspace: str, model_name: str | None) -> tuple[str, str]:
    """Resolve ``name`` or ``workspace/name`` to ``(workspace, name)``."""
    if not model_name or not model_name.strip():
        raise ConfigError("model_name is required when model_mode is 'gateway_model'")
    cleaned = model_name.strip()
    if "/" not in cleaned:
        return default_workspace, cleaned
    parts = cleaned.split("/")
    if len(parts) != 2 or not parts[0] or not parts[1]:
        raise ConfigError(f"gateway model {model_name!r} must be '<name>' or '<workspace>/<name>'")
    return parts[0], parts[1]


def mock_response_for_environment(environment: str) -> dict[str, object]:
    """Deterministic OpenAI chat completion body scored 1.0 by the environment."""
    content = r"\boxed{B}" if environment == "mcqa" else r"\boxed{4}"
    return {
        "id": f"chatcmpl-stress-{environment}",
        "object": "chat.completion",
        "created": 0,
        "model": "mock-model",
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": content},
                "finish_reason": "stop",
            }
        ],
        "usage": {"prompt_tokens": 8, "completion_tokens": 4, "total_tokens": 12},
    }


def gym_reward_metric_bundle() -> dict[str, object]:
    """Inline metric bundle payload matching ``GymRewardMetric`` + ``InlineMetricBundlePackager``."""
    metric = {
        "type": "gym_reward",
        "description": None,
        "labels": {},
        "supported_job_types": ["online", "offline"],
        "output_name": "reward",
        "reward_components": [],
    }
    digest = hashlib.sha256(json.dumps(metric, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
    return {
        "bundle_kind": "metric-bundle",
        "bundle_format_version": "v1",
        "metric_type": "gym_reward",
        "metadata": {"description": None, "labels": {}},
        "outputs": [
            {
                "name": "reward",
                "description": None,
                "value_json_schema": {
                    "description": "Continuous numeric metric value.",
                    "title": "ContinuousScore",
                    "type": "number",
                },
            }
        ],
        "secrets": {},
        "payload": {
            "kind": "inline",
            "digest": digest,
            "metric": metric,
        },
    }


def _row_task_id(row: Mapping[str, object]) -> str:
    canonical = json.dumps(row, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    return f"gym-{hashlib.sha256(canonical).hexdigest()[:59]}"


def _render_instruction(params: Mapping[str, object]) -> str:
    raw_input = params.get("input")
    if isinstance(raw_input, str):
        return raw_input
    if not isinstance(raw_input, list):
        return ""
    chunks: list[str] = []
    for message in raw_input:
        if not isinstance(message, dict):
            continue
        content = message.get("content")
        if isinstance(content, str) and content:
            chunks.append(content)
    return "\n\n".join(chunks)


def build_gym_tasks(environment: str, count: int, *, step_id: str) -> list[dict[str, object]]:
    """Build deterministic inline ``AgentEvalInputSpec`` task dicts without importing ``nemo_evals``."""
    metric_bundle = gym_reward_metric_bundle()
    tasks: list[dict[str, object]] = []
    for index in range(1, count + 1):
        if environment == "mcqa":
            prompt = (
                "You should output your final response letter inside \\boxed{} and nothing else. "
                f"Stress question {step_id} #{index}: What is 1 + 1?\n"
                "A: 1\n"
                "B: 2\n"
                "C: 3\n"
                "D: 4"
            )
            row: dict[str, object] = {
                "responses_create_params": {"input": [{"role": "user", "content": prompt}]},
                "options": [{"A": "1"}, {"B": "2"}, {"C": "3"}, {"D": "4"}],
                "expected_answer": "B",
                "grading_mode": "strict_single_letter_boxed",
                "uuid": str(uuid.uuid5(uuid.NAMESPACE_URL, f"stress-mcqa:{step_id}:{index}")),
            }
        elif environment == "math_with_judge":
            problem = f"Stress arithmetic {step_id} #{index}: Compute 2 + 2."
            row = {
                "responses_create_params": {
                    "input": [
                        {"role": "system", "content": _MATH_SYSTEM_PROMPT},
                        {"role": "user", "content": problem},
                    ]
                },
                "question": problem,
                "expected_answer": "4",
            }
        else:
            raise ConfigError(f"unsupported Gym environment {environment!r}")

        params = row["responses_create_params"]
        assert isinstance(params, dict)
        instruction = _render_instruction(params)
        extras = {key: value for key, value in row.items() if key != "responses_create_params"}
        inputs: dict[str, object] = {"gym_row": params}
        if instruction:
            inputs["instruction"] = instruction
        tasks.append(
            {
                "id": _row_task_id(row),
                "intent": "Gym row",
                "inputs": inputs,
                "reference": {},
                "metrics": [metric_bundle],
                "metadata": [{"key": "gym_row_extras", "value": extras}],
            }
        )
    return tasks


def build_gym_spec(
    step: Step,
    *,
    model_workspace: str,
    model_name: str,
    internal_base_url: str,
) -> dict[str, object]:
    """Build a valid ``AgentEvalInputSpec`` JSON payload for a colocated or built-in Gym job."""
    if step.environment is None:
        raise ConfigError(f"step {step.id} is missing Gym environment")
    tasks_per_job = step.tasks_per_job or 2
    num_repeats = step.num_repeats or 1
    eval_concurrency = step.eval_concurrency or 2
    startup_timeout_s = float(step.startup_timeout_s or 600)
    collection_timeout_s = float(step.collection_timeout_s or 180)
    route_url = model_entity_route_openai_url(
        base_url=internal_base_url,
        workspace=model_workspace,
        name=model_name,
    )
    api_key = "not-used-mock-provider" if step.model_mode == "igw_mock" else "not-used-gateway-model"
    hydra_params: dict[str, object] = {
        "policy_base_url": route_url,
        "policy_api_key": api_key,
        "policy_model_name": model_name,
    }
    if step.environment == "math_with_judge":
        hydra_params["math_with_judge"] = {
            "resources_servers": {
                "math_with_judge": {
                    "should_use_judge": False,
                }
            }
        }
    return {
        "tasks": build_gym_tasks(step.environment, tasks_per_job, step_id=step.id),
        "target": {
            "kind": "gym",
            "source": {
                "component": _SIMPLE_AGENT_COMPONENT,
                "config": _SIMPLE_AGENT_CONFIG,
            },
            "resources_server": step.environment,
            "model_type": "inference_provider",
            "bind_resources_server": True,
            "hydra_params": hydra_params,
            "num_repeats": num_repeats,
            "concurrency": eval_concurrency,
            "startup_timeout_s": startup_timeout_s,
            "collection_timeout_s": collection_timeout_s,
        },
    }


def ensure_igw_mock_model(
    client: NemoClient,
    *,
    workspace: str,
    model_name: str,
    mock_prefix: str,
    environment: str,
    timeout: float = _ROUTE_WAIT_TIMEOUT_S,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> None:
    """Create/refresh a mock provider + model + VM and wait until the IGW route returns the expected text."""
    mock_body = mock_response_for_environment(environment)
    expected_content = r"\boxed{B}" if environment == "mcqa" else r"\boxed{4}"
    if _probe_mock_route(client, workspace, model_name, expected_content):
        return

    prefixed_name = model_name if model_name.startswith(mock_prefix) else f"{mock_prefix}{model_name}"
    default_extra_headers = {
        _MOCK_RESPONSE_HEADER: json.dumps(mock_body),
        _MOCK_SERVED_MODELS_HEADER: json.dumps([model_name]),
    }
    models = ModelsClient.from_client(client)
    create_req = CreateModelProviderRequest(
        name=prefixed_name,
        host_url="http://mock.local",
        default_extra_headers=default_extra_headers,
    )
    try:
        models.create_provider(workspace=workspace, body=create_req)
    except ConflictError:
        models.delete_provider(workspace=workspace, name=prefixed_name)
        models.create_provider(workspace=workspace, body=create_req)

    models.update_provider_status(
        workspace=workspace,
        name=prefixed_name,
        body=UpdateModelProviderStatusRequest(
            served_models=[
                ServedModelMapping(
                    model_entity_id=f"{workspace}/{model_name}",
                    served_model_name=model_name,
                )
            ]
        ),
    )
    models.create_model(
        workspace=workspace,
        body=CreateModelEntityRequest(
            name=model_name,
            backend_format=BackendFormat.OPENAI_CHAT,
            model_providers=[f"{workspace}/{prefixed_name}"],
        ),
        exist_ok=True,
    ).data()

    _wait_for_model_and_vm(
        client,
        workspace=workspace,
        model_name=model_name,
        timeout=timeout,
        clock=clock,
        sleep=sleep,
    )
    _wait_for_stable_chat_route(
        client,
        workspace=workspace,
        model_name=model_name,
        expected_content=expected_content,
        timeout=timeout,
        clock=clock,
        sleep=sleep,
    )
    log.info("ready mock model %s/%s (provider %s)", workspace, model_name, prefixed_name)


def verify_gateway_model(
    client: NemoClient,
    *,
    workspace: str,
    model_name: str,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> None:
    """Confirm a pre-registered gateway model entity exists and route it through a VirtualModel.

    The Gym route resolves a VirtualModel by name, so an entity without one returns 404 at inference time.
    Create the VirtualModel for the entity when it is missing and wait for it to route, as the mock path does.
    """
    models = ModelsClient.from_client(client)
    vmodels = VirtualModelsClient.from_client(client)
    try:
        vmodels.get_virtual_model(workspace=workspace, name=model_name)
        return
    except NotFoundError:
        pass
    try:
        models.get_model(workspace=workspace, name=model_name)
    except NotFoundError as exc:
        raise ConfigError(f"gateway_model {workspace}/{model_name} was not found") from exc
    _wait_for_model_and_vm(
        client,
        workspace=workspace,
        model_name=model_name,
        timeout=_ROUTE_WAIT_TIMEOUT_S,
        clock=clock,
        sleep=sleep,
    )


def _probe_mock_route(client: NemoClient, workspace: str, model_name: str, expected_content: str) -> bool:
    gateway = InferenceGatewayClient.from_client(client)
    try:
        response = gateway.with_options(timeout=5.0).model_post(
            trailing_uri="v1/chat/completions",
            workspace=workspace,
            name=model_name,
            body=JsonBody({"model": model_name, "messages": [{"role": "user", "content": "ping"}]}),
        )
        payload = response.data() if hasattr(response, "data") else None
    except (NemoHTTPError, NemoTransportError):
        return False
    return _extract_reply_content(payload) == expected_content


def _wait_for_model_and_vm(
    client: NemoClient,
    *,
    workspace: str,
    model_name: str,
    timeout: float,
    clock: Callable[[], float],
    sleep: Callable[[float], None],
) -> None:
    gateway = InferenceGatewayClient.from_client(client)
    vmodels = VirtualModelsClient.from_client(client)
    deadline = clock() + timeout
    last_error: str = "unseen"
    while True:
        vmodels.create_virtual_model(
            workspace=workspace,
            body=CreateVirtualModelRequest(
                name=model_name,
                default_model_entity=f"{workspace}/{model_name}",
                autoprovisioned=False,
            ),
            exist_ok=True,
        )
        try:
            gateway.with_options(timeout=10.0).model_get(
                workspace=workspace,
                name=model_name,
                trailing_uri="v1/models",
            )
            return
        except NotFoundError as exc:
            last_error = f"404 {exc}"
        except NemoHTTPError as exc:
            _raise_if_mock_disabled(exc)
            if exc.status_code not in _TRANSIENT_ROUTE_STATUSES:
                raise
            last_error = redact(f"HTTP {exc.status_code}: {exc.detail}")
        except NemoTransportError as exc:
            last_error = redact(str(exc))
        remaining = deadline - clock()
        if remaining <= 0:
            raise MockModeError(
                f"mock model {workspace}/{model_name} /v1/models did not become ready in {timeout:.0f}s ({last_error})"
            )
        sleep(min(_ROUTE_POLL_INTERVAL_S, remaining))


def _wait_for_stable_chat_route(
    client: NemoClient,
    *,
    workspace: str,
    model_name: str,
    expected_content: str,
    timeout: float,
    clock: Callable[[], float],
    sleep: Callable[[float], None],
) -> None:
    gateway = InferenceGatewayClient.from_client(client)
    deadline = clock() + timeout
    stable_since: float | None = None
    last_detail = "unseen"
    while True:
        remaining = deadline - clock()
        if remaining <= 0:
            break
        try:
            response = gateway.with_options(timeout=min(10.0, remaining)).model_post(
                trailing_uri="v1/chat/completions",
                workspace=workspace,
                name=model_name,
                body=JsonBody({"model": model_name, "messages": [{"role": "user", "content": "ping"}]}),
            )
            payload = response.data() if hasattr(response, "data") else None
        except NemoTransportError as exc:
            stable_since = None
            last_detail = redact(str(exc))
        except NemoHTTPError as exc:
            stable_since = None
            _raise_if_mock_disabled(exc)
            if exc.status_code not in _TRANSIENT_ROUTE_STATUSES:
                raise
            last_detail = redact(f"HTTP {exc.status_code}: {exc.detail}")
        else:
            content = _extract_reply_content(payload)
            if content == expected_content:
                now = clock()
                if stable_since is None:
                    stable_since = now
                if now - stable_since >= _ROUTE_STABLE_SECONDS:
                    return
            else:
                stable_since = None
                last_detail = f"unexpected mock response {content!r} (expected {expected_content!r})"
        remaining = deadline - clock()
        if remaining <= 0:
            break
        sleep(min(_ROUTE_POLL_INTERVAL_S, remaining))
    raise MockModeError(
        f"mock model route {workspace}/{model_name} failed to stabilize within {timeout:.0f}s: {last_detail}"
    )


def _raise_if_mock_disabled(exc: NemoHTTPError) -> None:
    body = json.dumps(exc.body, default=str) if exc.body is not None else str(exc.detail or "")
    if exc.status_code == 502 and "Cannot connect to host mock.local" in body:
        raise MockModeError(
            "IGW could not reach mock.local; mock-provider mode is disabled on this deployment "
            "(configure NHX_INFERENCE_GATEWAY_MOCK_PROVIDER_PREFIX=igw-mock-)"
        ) from exc


def _extract_reply_content(payload: object) -> str | None:
    if not isinstance(payload, dict):
        return None
    choices = payload.get("choices")
    if not isinstance(choices, list) or not choices:
        return None
    first = choices[0]
    if not isinstance(first, dict):
        return None
    message = first.get("message")
    if not isinstance(message, dict):
        return None
    content = message.get("content")
    return content if isinstance(content, str) else None
