# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Record a per-request ATIF trajectory for Remote Agent invocations.

Fabric's Remote Agent adapter declares Relay only in ``remote_service`` mode, with ATOF as its
sole output: Relay runs inside the remote service, so Fabric cannot produce an ATIF trajectory
for it and rejects a configuration that asks for one. Helix still sees each request's input,
final output, usage and timing, so it builds the trajectory itself and posts it to the ATIF HTTP
storage the backend wires for every other harness (see ``intake_export``).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import uuid
from collections.abc import AsyncGenerator, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Self

import httpx
from nemo_agents_plugin.agent_config import AgentConfig, ModelConfig
from nemo_agents_plugin.fabric.adapters import HARNESS_ADAPTER_IDS
from nemo_helix_plugin.agents.post_run_actions import FabricRuntimeResult
from nemo_helix_plugin.intake.types import AtifAgentParam, AtifCreateParams, AtifFinalMetricsParam, AtifStepParam

logger = logging.getLogger(__name__)

REMOTE_AGENT_ADAPTER_ID = HARNESS_ADAPTER_IDS["remote-agent"]
ATIF_SCHEMA_VERSION = "ATIF-v1.7"
DEFAULT_AGENT_VERSION = "unknown"
# Relay's own default for ATIF HTTP storage.
DEFAULT_EXPORT_TIMEOUT_SECONDS = 3.0
# The key the adapter sends a Relay-streaming remote service, so its own events join this trajectory.
FABRIC_REQUEST_ID_KEY = "nemo_fabric_request_id"


@dataclass(frozen=True, slots=True)
class AtifHttpSink:
    """One ATIF HTTP storage destination, resolved the way Relay resolves it."""

    endpoint: str
    headers: dict[str, str] = field(default_factory=dict)
    timeout_seconds: float = DEFAULT_EXPORT_TIMEOUT_SECONDS


@dataclass(slots=True)
class RemoteAgentTurn:
    """What Helix observed of one request to a remote agent."""

    input: Any
    session_root: str | None = None
    request_id: str | None = None
    started_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    ended_at: datetime | None = None
    result: FabricRuntimeResult | None = None
    error: BaseException | None = None

    def complete(self, result: FabricRuntimeResult) -> None:
        self.result = result
        self.ended_at = datetime.now(UTC)


class RemoteAgentTrajectoryRecorder:
    """Build and export one ATIF trajectory per Remote Agent request."""

    def __init__(
        self,
        *,
        sinks: Sequence[AtifHttpSink],
        agent_name: str,
        agent_version: str = DEFAULT_AGENT_VERSION,
        model_name: str | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._sinks = tuple(sinks)
        self._agent_name = agent_name
        self._agent_version = agent_version
        self._model_name = model_name
        self._transport = transport
        self._pending: set[asyncio.Task[None]] = set()

    @classmethod
    def from_agent_config(
        cls, config: AgentConfig, *, transport: httpx.AsyncBaseTransport | None = None
    ) -> Self | None:
        """Return a recorder when *config* runs a Remote Agent with ATIF HTTP storage enabled."""
        harness = config.harnesses.get(config.default_harness) if config.default_harness is not None else None
        if harness is None or HARNESS_ADAPTER_IDS.get(harness.kind, harness.kind) != REMOTE_AGENT_ADAPTER_ID:
            return None
        telemetry = config.telemetry
        if not telemetry.enabled or (telemetry.provider or "relay") != "relay":
            return None
        atif = telemetry.atif
        if not isinstance(atif, dict) or atif.get("enabled") is not True:
            return None
        sinks = _http_sinks(atif.get("storage"))
        if not sinks:
            logger.info("Remote Agent ATIF has no HTTP storage; Helix records trajectories only to HTTP storage.")
            return None
        model = harness.model or _default_model(config)
        return cls(
            sinks=sinks,
            agent_name=_non_empty_string(atif.get("agent_name")) or telemetry.agent_name or config.name,
            agent_version=_non_empty_string(atif.get("agent_version")) or DEFAULT_AGENT_VERSION,
            model_name=_non_empty_string(atif.get("model_name")) or (model.model if model is not None else None),
            transport=transport,
        )

    def submit(self, turn: RemoteAgentTurn) -> None:
        """Export *turn* in the background; :meth:`aclose` waits for every submitted export."""
        task = asyncio.create_task(self.export(self.build_trajectory(turn)))
        self._pending.add(task)
        task.add_done_callback(self._pending.discard)

    async def aclose(self) -> None:
        await asyncio.gather(*self._pending, return_exceptions=True)

    def build_trajectory(self, turn: RemoteAgentTurn) -> AtifCreateParams:
        result = turn.result
        ended_at = turn.ended_at or datetime.now(UTC)
        request_id = (result.request_id if result is not None else None) or turn.request_id
        invocation_id = (result.invocation_id if result is not None else None) or request_id or uuid.uuid4().hex
        usage = _usage(result.usage if result is not None else None)

        agent_step: AtifStepParam = {
            "step_id": 2,
            "source": "agent",
            "timestamp": ended_at.isoformat(),
            "message": result.response if result is not None and isinstance(result.response, str) else "",
            "extra": {
                "invocation": {"start_timestamp": turn.started_at.timestamp(), "end_timestamp": ended_at.timestamp()}
            },
        }
        if self._model_name is not None:
            agent_step["model_name"] = self._model_name
        step_metrics = _step_metrics(usage)
        if step_metrics:
            agent_step["metrics"] = step_metrics

        agent: AtifAgentParam = {"name": self._agent_name, "version": self._agent_version}
        if self._model_name is not None:
            agent["model_name"] = self._model_name

        extra: dict[str, Any] = {"harness_adapter_id": REMOTE_AGENT_ADAPTER_ID}
        if request_id is not None:
            extra[FABRIC_REQUEST_ID_KEY] = request_id
        if result is not None and result.runtime_id is not None:
            extra["fabric_runtime_id"] = result.runtime_id
        error = _trajectory_error(turn)
        if error is not None:
            extra["error"] = error

        return {
            "schema_version": ATIF_SCHEMA_VERSION,
            "session_id": turn.session_root or request_id or invocation_id,
            "trajectory_id": invocation_id,
            "agent": agent,
            "steps": [
                {
                    "step_id": 1,
                    "source": "user",
                    "timestamp": turn.started_at.isoformat(),
                    "message": _message_text(turn.input),
                },
                agent_step,
            ],
            "final_metrics": _final_metrics(usage),
            "extra": extra,
        }

    async def export(self, trajectory: AtifCreateParams) -> None:
        """Post *trajectory* to every sink; a failed export is logged, never raised."""
        async with httpx.AsyncClient(transport=self._transport) as client:
            for sink in self._sinks:
                try:
                    response = await client.post(
                        sink.endpoint, json=trajectory, headers=sink.headers, timeout=sink.timeout_seconds
                    )
                    response.raise_for_status()
                except httpx.HTTPError:
                    logger.warning("Could not export a Remote Agent trajectory to %s.", sink.endpoint, exc_info=True)


@asynccontextmanager
async def recorded_turn(
    recorder: RemoteAgentTrajectoryRecorder | None,
    input: Any,
    *,
    session_root: str | None = None,
    request_id: str | None = None,
) -> AsyncGenerator[RemoteAgentTurn, None]:
    """Time one request and hand it to *recorder* when it ends, however it ends."""
    turn = RemoteAgentTurn(input=input, session_root=session_root, request_id=request_id)
    try:
        yield turn
    except BaseException as error:
        turn.error = error
        raise
    finally:
        if recorder is not None:
            recorder.submit(turn)


def _http_sinks(storage: Any) -> list[AtifHttpSink]:
    if not isinstance(storage, list):
        return []
    sinks: list[AtifHttpSink] = []
    for entry in storage:
        if not isinstance(entry, Mapping) or entry.get("type") != "http":
            continue
        endpoint = entry.get("endpoint")
        if not isinstance(endpoint, str) or not endpoint:
            continue
        timeout_millis = entry.get("timeout_millis")
        sinks.append(
            AtifHttpSink(
                endpoint=endpoint,
                headers=_sink_headers(entry),
                timeout_seconds=(
                    timeout_millis / 1000
                    if isinstance(timeout_millis, int) and not isinstance(timeout_millis, bool) and timeout_millis > 0
                    else DEFAULT_EXPORT_TIMEOUT_SECONDS
                ),
            )
        )
    return sinks


def _sink_headers(entry: Mapping[str, Any]) -> dict[str, str]:
    headers = entry.get("headers")
    resolved = {str(key): str(value) for key, value in headers.items()} if isinstance(headers, Mapping) else {}
    header_env = entry.get("header_env")
    if isinstance(header_env, Mapping):
        for name, env_name in header_env.items():
            value = os.environ.get(str(env_name))
            if value is None:
                logger.warning("ATIF storage header %s names unset environment variable %s.", name, env_name)
                continue
            resolved[str(name)] = value
    return resolved


def _default_model(config: AgentConfig) -> ModelConfig | None:
    model = config.models.get("default")
    if model is None and len(config.models) == 1:
        return next(iter(config.models.values()))
    return model


def _non_empty_string(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def _message_text(value: Any) -> str:
    if isinstance(value, str):
        return value
    return json.dumps(value, default=str)


def _usage(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _count(usage: Mapping[str, Any], key: str) -> int | None:
    value = usage.get(key)
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _cost(usage: Mapping[str, Any]) -> float | None:
    value = usage.get("cost_usd")
    return float(value) if isinstance(value, int | float) and not isinstance(value, bool) else None


def _step_metrics(usage: Mapping[str, Any]) -> dict[str, Any]:
    metrics = {
        "prompt_tokens": _count(usage, "input_tokens"),
        "completion_tokens": _count(usage, "output_tokens"),
        "cached_tokens": _count(usage, "cached_input_tokens"),
        "cost_usd": _cost(usage),
    }
    return {key: value for key, value in metrics.items() if value is not None}


def _final_metrics(usage: Mapping[str, Any]) -> AtifFinalMetricsParam:
    metrics: AtifFinalMetricsParam = {"total_steps": 2}
    if (prompt_tokens := _count(usage, "input_tokens")) is not None:
        metrics["total_prompt_tokens"] = prompt_tokens
    if (completion_tokens := _count(usage, "output_tokens")) is not None:
        metrics["total_completion_tokens"] = completion_tokens
    if (cached_tokens := _count(usage, "cached_input_tokens")) is not None:
        metrics["total_cached_tokens"] = cached_tokens
    if (cost := _cost(usage)) is not None:
        metrics["total_cost_usd"] = cost
    return metrics


def _trajectory_error(turn: RemoteAgentTurn) -> dict[str, str] | None:
    """Intake marks the trace failed from the root ``extra.error`` ``type`` and ``message``."""
    if turn.error is not None:
        return {"type": type(turn.error).__name__, "message": str(turn.error) or type(turn.error).__name__}
    result = turn.result
    if result is None:
        return {"type": "incomplete", "message": "The request ended before the remote agent returned a result."}
    if result.status == "succeeded":
        return None
    if isinstance(result.error, Mapping):
        code = _non_empty_string(result.error.get("code")) or result.status
        message = _non_empty_string(result.error.get("message")) or f"Remote agent invocation {result.status}."
        return {"type": code, "message": message}
    return {"type": result.status, "message": f"Remote agent invocation {result.status}."}
