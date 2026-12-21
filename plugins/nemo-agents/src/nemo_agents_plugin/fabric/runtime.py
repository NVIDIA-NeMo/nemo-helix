# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Runtime execution helpers for Fabric-backed agents.

This module is the internal Platform boundary around Fabric SDK runtime
execution. It accepts already-translated in-memory FabricConfig objects and
normalizes Fabric runtime results/errors for Platform callers.

It intentionally does not own Platform agent config loading, FabricConfig
translation, CLI/API wiring, deploy semantics, or durable session management.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncGenerator, AsyncIterator, Mapping, Sequence
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any, TypedDict, TypeVar

from nemo_agents_plugin.fabric.environment import remove_deepagents_workspace

# CI type-checks this plugin via ty extra-paths without installing nemo-agents deps.
from nemo_fabric import (
    Fabric,
    FabricConfig,
    FabricError,
    RunRequest,
    RunResult,
    Runtime,
    RuntimeStatus,
)

# Defined in the plugin contract package so a post-run action author can read a result
# without depending on this package. Re-exported here for convenience.
from nemo_helix_plugin.agents.post_run_actions import (
    FabricRuntimeResult as FabricRuntimeResult,
)
from nemo_helix_plugin.dependency_help import missing_module_name

logger = logging.getLogger(__name__)
_T = TypeVar("_T")


class StreamingMethod(StrEnum):
    """How serving obtains output for an OpenAI streaming response."""

    RELAY = "relay"
    OPENAI = "openai"
    BUFFERED = "buffered"


@dataclass(frozen=True, slots=True)
class FabricInvocationRequest:
    """Platform-owned request for one invocation on an active Fabric runtime."""

    input: Any = ""
    request_id: str | None = None
    caller_context: dict[str, Any] = field(default_factory=dict)
    timeout_seconds: float | None = None
    relay_session_root: str | None = None


@dataclass(frozen=True, slots=True)
class FabricOneShotRequest:
    """Platform-owned request for one ephemeral Fabric runtime invocation.

    This is an internal bridge type. The fields are intentionally close to
    Fabric's ``RunRequest`` while preserving Platform-owned lifecycle inputs
    such as ``base_dir`` and timeout policy.
    """

    fabric_config: FabricConfig
    base_dir: Path | str
    input: Any = ""
    request_id: str | None = None
    caller_context: dict[str, Any] = field(default_factory=dict)
    overrides: dict[str, Any] | None = None
    timeout_seconds: float | None = None
    relay_session_root: str | None = None
    # Set only for private serving workspaces owned by this invocation.
    workspace_dir: Path | None = None


class FabricRuntimeStream:
    """Platform-owned handle for one streaming Fabric runtime invocation."""

    def __init__(
        self,
        stream: Any,
        timeout_seconds: float | None = None,
        *,
        streaming_method: StreamingMethod = StreamingMethod.RELAY,
    ) -> None:
        self._stream = stream
        self._timeout_seconds = timeout_seconds
        self.streaming_method = streaming_method
        self.succeeded = False

    async def records(self) -> AsyncIterator[dict[str, Any]]:
        """Yield Relay records or native OpenAI chunks; buffered runs have neither."""
        if self.streaming_method is StreamingMethod.BUFFERED:
            return
        try:
            async for record in self._stream:
                yield dict(record)
        except TimeoutError as error:
            raise FabricRuntimeTimeoutError(
                _timeout_error_message(self._timeout_seconds),
            ) from error
        except FabricError as error:
            raise _invocation_error(error, streaming=True) from error

    async def result(self) -> FabricRuntimeResult:
        """Return the authoritative terminal Fabric result for this stream and record whether it succeeded."""
        if self.streaming_method is StreamingMethod.BUFFERED:
            result = await asyncio.shield(self._stream)
        else:
            try:
                run_result = await asyncio.wait_for(
                    self._stream.result(),
                    timeout=self._timeout_seconds,
                )
            except TimeoutError as error:
                raise FabricRuntimeTimeoutError(
                    _timeout_error_message(self._timeout_seconds),
                ) from error
            except FabricError as error:
                raise _invocation_error(error, streaming=True) from error
            result = _normalize_fabric_run_result(run_result)
        self.succeeded = result.status == "succeeded"
        return result

    async def aclose(self) -> None:
        """Finalize unread stream records without cancelling the harness turn, recording a buffered turn's outcome."""
        try:
            if self.streaming_method is StreamingMethod.BUFFERED:
                result = await asyncio.shield(self._stream)
                self.succeeded = result.status == "succeeded"
            else:
                await self._stream.aclose()
        except FabricError as error:
            raise FabricRuntimeExecutionError(
                f"Fabric runtime streaming cleanup failed: {error}",
            ) from error


class FabricRuntimeExecutionError(RuntimeError):
    """Raised when Fabric cannot return a normalized runtime result."""

    def __init__(self, message: str, *, missing_module: str | None = None) -> None:
        super().__init__(message)
        self.missing_module = missing_module


class FabricRuntimeStartError(FabricRuntimeExecutionError):
    """Raised when Fabric cannot start a runtime."""


class FabricRuntimeTimeoutError(FabricRuntimeExecutionError):
    """Raised when a Fabric runtime invocation times out."""


class FabricStreamingOptions(TypedDict, total=False):
    launch_collector: bool


def fabric_streaming_options(config: FabricConfig) -> FabricStreamingOptions:
    """Use the remote service's shared collector for Remote Agent streaming."""
    harness = config.harness
    if harness is None or harness.adapter_id != "nvidia.fabric.remote-agent":
        return {}
    if harness.settings.get("relay_streaming") is not True:
        raise FabricRuntimeStartError("Remote Agent streaming requires harness.settings.relay_streaming: true.")
    if harness.settings.get("api_type", "openai-responses") not in {"openai-responses", "openai-completions"}:
        raise FabricRuntimeStartError("Remote Agent streaming requires openai-responses or openai-completions.")
    relay = config.relay
    observability = relay.observability if relay is not None else None
    atof = observability.atof if observability is not None else None
    atof_config = atof if isinstance(atof, dict) else atof.model_dump() if atof is not None else {}
    sinks = atof_config.get("sinks") or []
    collectors = [sink for sink in sinks if sink.get("name") == "nemo-fabric-stream"]
    if (
        atof is None
        or not atof_config.get("enabled")
        or len(collectors) != 1
        or collectors[0].get("type") != "stream"
        or not str(collectors[0].get("url", "")).startswith(("http://", "https://"))
    ):
        raise FabricRuntimeStartError(
            "Remote Agent streaming requires telemetry.atof.enabled: true and one HTTP(S) "
            "stream sink named nemo-fabric-stream pointing to the shared collector."
        )
    return {"launch_collector": False}


def _timeout_error_message(timeout_seconds: float | None) -> str:
    if timeout_seconds is None:
        return "Fabric runtime invocation timed out."
    return f"Fabric runtime invocation timed out after {timeout_seconds:g}s."


def _invocation_error(error: FabricError, *, streaming: bool = False) -> FabricRuntimeExecutionError:
    if error.code == "timeout" and error.stage == "invoke":
        return FabricRuntimeTimeoutError(f"Fabric runtime invocation timed out: {error}")
    operation = "streaming" if streaming else "invocation"
    return FabricRuntimeExecutionError(
        f"Fabric runtime {operation} failed: {error}",
        missing_module=missing_module_name(error),
    )


async def invoke_fabric_runtime(
    runtime: Runtime,
    request: FabricInvocationRequest,
) -> FabricRuntimeResult:
    """Invoke an active Fabric runtime without changing its lifecycle."""
    try:
        result = await asyncio.wait_for(
            runtime.invoke(request=_with_platform_invocation_context(request)),
            timeout=request.timeout_seconds,
        )
    except TimeoutError as error:
        raise FabricRuntimeTimeoutError(
            _timeout_error_message(request.timeout_seconds),
        ) from error
    except FabricError as error:
        raise _invocation_error(error) from error

    return _normalize_fabric_run_result(result)


def stream_fabric_runtime(
    runtime: Runtime,
    request: FabricInvocationRequest,
    *,
    streaming_method: StreamingMethod = StreamingMethod.RELAY,
) -> FabricRuntimeStream:
    """Start streaming one turn on an active Fabric runtime."""
    try:
        if streaming_method is StreamingMethod.RELAY:
            stream = runtime.invoke_stream(request=_with_platform_invocation_context(request))
        elif streaming_method is StreamingMethod.OPENAI:
            stream = runtime.invoke_openai_stream(request=_with_platform_invocation_context(request))
        else:
            # Start once and keep the turn alive if the SSE consumer disconnects.
            stream = asyncio.create_task(invoke_fabric_runtime(runtime, request))
    except FabricError as error:
        raise _invocation_error(error, streaming=True) from error
    return FabricRuntimeStream(stream, request.timeout_seconds, streaming_method=streaming_method)


async def run_fabric_agent_once(
    request: FabricOneShotRequest,
    *,
    fabric: Any | None = None,
) -> FabricRuntimeResult:
    """Start an ephemeral Fabric runtime, invoke it once, and stop it."""
    fabric_client = fabric or Fabric()
    async with _one_shot_runtime(request, fabric=fabric_client) as runtime:
        try:
            result = await asyncio.wait_for(
                runtime.invoke(request=_with_platform_invocation_context(request)),
                timeout=request.timeout_seconds,
            )
        except TimeoutError as error:
            raise FabricRuntimeTimeoutError(
                _timeout_error_message(request.timeout_seconds),
            ) from error
        except FabricError as error:
            raise _invocation_error(error) from error

    return _normalize_fabric_run_result(result)


@asynccontextmanager
async def stream_fabric_agent_once(
    request: FabricOneShotRequest,
    *,
    fabric: Any | None = None,
    streaming_method: StreamingMethod = StreamingMethod.RELAY,
) -> AsyncGenerator[FabricRuntimeStream, None]:
    """Start an ephemeral Fabric runtime and keep it alive for one stream."""
    fabric_client = fabric or Fabric()
    async with _one_shot_runtime(
        request, fabric=fabric_client, streaming=streaming_method is StreamingMethod.RELAY
    ) as runtime:
        yield stream_fabric_runtime(
            runtime,
            FabricInvocationRequest(
                input=request.input,
                request_id=request.request_id,
                caller_context=request.caller_context,
                relay_session_root=request.relay_session_root,
                timeout_seconds=request.timeout_seconds,
            ),
            streaming_method=streaming_method,
        )


@asynccontextmanager
async def _one_shot_runtime(
    request: FabricOneShotRequest,
    *,
    fabric: Any,
    streaming: bool = False,
) -> AsyncGenerator[Runtime, None]:
    runtime: Runtime | None = None
    entered = False
    try:
        async with AsyncExitStack() as stack:

            async def start() -> None:
                nonlocal runtime
                runtime = await fabric.start_runtime(
                    request.fabric_config,
                    base_dir=request.base_dir,
                    overrides=request.overrides,
                    streaming=streaming,
                    **(fabric_streaming_options(request.fabric_config) if streaming else {}),
                )

            try:
                if request.workspace_dir is None:
                    await start()
                else:
                    await await_resource_task(asyncio.create_task(start()))
                assert runtime is not None
                runtime = await stack.enter_async_context(runtime)
                entered = True
            except FabricError as error:
                raise FabricRuntimeStartError(
                    f"Fabric runtime startup failed: {error}",
                    missing_module=missing_module_name(error),
                ) from error
            yield runtime
    except FabricError as error:
        raise FabricRuntimeExecutionError(f"Fabric runtime cleanup failed: {error}") from error
    finally:
        try:
            if request.workspace_dir is not None and runtime is not None and not entered:
                try:
                    await await_resource_task(asyncio.create_task(runtime.stop()))
                except Exception:
                    logger.exception("Failed to stop Fabric runtime after one-shot startup was interrupted.")
        finally:
            await release_fabric_workspace(request.workspace_dir, runtime=runtime)


async def await_resource_task(task: asyncio.Future[_T]) -> _T:
    """Finish a resource operation before propagating caller cancellation."""
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        while not task.done():
            try:
                await asyncio.shield(task)
            except (asyncio.CancelledError, Exception):
                pass
        if not task.cancelled():
            task.exception()
        raise


async def release_fabric_workspace(workspace: Path | None, *, runtime: Runtime | None = None) -> None:
    """Release owned storage only once its runtime has stopped."""
    if workspace is None:
        return
    if runtime is not None and runtime.status is not RuntimeStatus.STOPPED:
        logger.warning("Retaining DeepAgents workspace %s: runtime shutdown was not confirmed.", workspace)
        return
    await await_resource_task(asyncio.create_task(asyncio.to_thread(remove_deepagents_workspace, workspace)))


def _with_platform_invocation_context(request: FabricInvocationRequest | FabricOneShotRequest) -> RunRequest:
    """Preserve Platform invocation metadata when calling Fabric."""
    request_kwargs: dict[str, Any] = {
        "context": request.caller_context,
        "relay_session_root": request.relay_session_root,
        "input": request.input,
    }
    if request.request_id is not None:
        request_kwargs["request_id"] = request.request_id

    return RunRequest(**request_kwargs)


def _normalize_fabric_run_result(result: RunResult) -> FabricRuntimeResult:
    """Convert Fabric's SDK result into the Platform runtime result shape."""
    output = _to_plain_value(result.output)
    response = output.get("response") if isinstance(output, Mapping) else None
    if isinstance(output, Mapping) and "response" not in output and isinstance(output.get("output"), str):
        response = output["output"]
    return FabricRuntimeResult(
        status=result.status,
        output=output,
        response=response,
        error=_to_plain_value(result.error),
        artifacts=_to_plain_value(result.artifacts),
        telemetry=_to_plain_value(result.telemetry),
        events=_to_plain_value(result.events),
        metadata=_to_plain_value(result.metadata),
        runtime_id=result.runtime_id,
        invocation_id=result.invocation_id,
        request_id=result.request_id,
    )


def _to_plain_value(value: Any) -> Any:
    """Convert Fabric SDK mapping objects into plain Platform-owned values."""
    if hasattr(value, "to_mapping"):
        return _to_plain_value(value.to_mapping())
    if isinstance(value, Mapping):
        return {key: _to_plain_value(item) for key, item in value.items()}
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
        return [_to_plain_value(item) for item in value]
    return value
