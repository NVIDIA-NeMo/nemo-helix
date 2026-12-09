# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import os
import time
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import data_designer.config as dd
import pandas as pd
import pytest
from anonymizer.config.anonymizer_config import AnonymizerConfig, AnonymizerInput
from anonymizer.config.replace_strategies import Redact
from data_designer.config.models import ModelProvider as DDModelProvider
from data_designer.engine.models.usage_events import TokenUsageEvent, emit_token_usage_event
from nemo_anonymizer_plugin.app import context as context_module
from nemo_anonymizer_plugin.app.errors import AnonymizerInvalidConfigError
from nemo_anonymizer_plugin.app.input import AnonymizerInputSpec
from nemo_anonymizer_plugin.app.model_configs import SelectedModelsOverrides
from nemo_anonymizer_plugin.app.model_preflight import ModelCheckResult, ModelIssue
from nemo_anonymizer_plugin.functions import _preview_progress as progress_module
from nemo_anonymizer_plugin.functions import _preview_worker as worker_module
from nemo_anonymizer_plugin.functions import preview as preview_module
from nemo_anonymizer_plugin.functions._preview_logs import request_callback_cvar
from nemo_anonymizer_plugin.functions._preview_progress import request_model_call_cvar
from nemo_anonymizer_plugin.functions.preview import (
    LogFrame,
    PreviewFunction,
    PreviewSpec,
    ProgressFrame,
    TraceDatasetFrame,
)
from nemo_helix_plugin.client.client import AsyncNemoClient
from nemo_helix_plugin.function_context import FunctionContext
from pydantic import BaseModel


def _preview_spec() -> PreviewSpec:
    return PreviewSpec(
        config=AnonymizerConfig(replace=Redact()),
        data=AnonymizerInputSpec(source="https://example.com/input.csv", text_column="biography"),
        model_configs=[dd.ModelConfig(alias="detector", model="test/model", provider="provider")],
        num_records=1,
    )


def test_preview_worker_sends_original_text_column_metadata(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    frames: list[BaseModel] = []
    trace_dataframe = pd.DataFrame([{"biography": "hello"}])
    trace_dataframe.attrs["original_text_column"] = "biography"

    class FakeResult:
        dataframe = pd.DataFrame([{"biography": "hello"}])
        failed_records: list[object] = []

        def __init__(self) -> None:
            self.trace_dataframe = trace_dataframe

    class FakeAnonymizer:
        def preview(self, **kwargs: object) -> FakeResult:
            return FakeResult()

    monkeypatch.setattr(worker_module, "_make_anonymizer", lambda **kwargs: FakeAnonymizer())

    worker_module._make_preview(
        frames.append,
        _preview_spec(),
        data=AnonymizerInput(source="https://example.com/input.csv", text_column="biography"),
        model_configs_yaml="model_configs:\n- alias: detector\n  model: test/model\n  provider: provider\n",
        dd_providers=None,
        num_records=1,
    )

    trace_frame = next(frame for frame in frames if isinstance(frame, TraceDatasetFrame))
    assert trace_frame.original_text_column == "biography"


def test_preview_worker_writes_artifacts_outside_read_only_working_directory(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    # A deployed service runs from a read-only working directory. Upstream's
    # default artifact dir is relative to it, so preview must pass its own.
    if os.geteuid() == 0:
        pytest.skip("root ignores directory permissions")
    read_only_cwd = tmp_path / "cwd"
    read_only_cwd.mkdir()
    read_only_cwd.chmod(0o555)
    monkeypatch.chdir(read_only_cwd)
    seen: dict[str, Path] = {}

    class FakeResult:
        dataframe = pd.DataFrame([{"biography": "hello"}])
        trace_dataframe = pd.DataFrame([{"biography": "hello"}])
        failed_records: list[object] = []

    class FakeAnonymizer:
        def __init__(self, artifact_path: Path) -> None:
            self.artifact_path = artifact_path

        def preview(self, **kwargs: object) -> FakeResult:
            # Mirrors upstream, which writes intermediate files under artifact_path.
            (self.artifact_path / "run").mkdir(parents=True)
            (self.artifact_path / "run" / "trace.parquet").write_text("trace")
            return FakeResult()

    def fake_make_anonymizer(*, artifact_path: Path, **kwargs: object) -> FakeAnonymizer:
        seen["artifact_path"] = artifact_path
        return FakeAnonymizer(artifact_path)

    monkeypatch.setattr(worker_module, "_make_anonymizer", fake_make_anonymizer)

    try:
        worker_module._make_preview(
            [].append,
            _preview_spec(),
            data=AnonymizerInput(source="https://example.com/input.csv", text_column="biography"),
            model_configs_yaml="model_configs:\n- alias: detector\n  model: test/model\n  provider: provider\n",
            dd_providers=None,
            num_records=1,
        )
    finally:
        read_only_cwd.chmod(0o755)

    artifact_path = seen["artifact_path"]
    assert artifact_path.is_absolute()
    assert not artifact_path.is_relative_to(read_only_cwd)
    assert not artifact_path.exists(), "per-preview artifact dir should be removed afterwards"


def test_make_anonymizer_passes_artifact_path_to_gliner_detector(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, object] = {}

    def fake_build(**kwargs: object) -> object:
        captured.update(kwargs)
        return object()

    monkeypatch.setattr(worker_module, "build_gliner_anonymizer", fake_build)

    worker_module._make_anonymizer(
        model_configs_yaml="model_configs: []",
        dd_providers=None,
        artifact_path=Path("/scratch/preview"),
    )

    assert captured["artifact_path"] == Path("/scratch/preview")


def test_preview_worker_requires_model_configs() -> None:
    with pytest.raises(RuntimeError, match="requires resolved model_configs"):
        worker_module._make_anonymizer(model_configs_yaml="", dd_providers=None, artifact_path=Path("unused"))


def test_make_anonymizer_uses_gateway_when_caller_supplies_detector(monkeypatch: pytest.MonkeyPatch) -> None:
    # When the caller supplies its own detector, the worker must build the plain
    # gateway Anonymizer and must NOT spin up the in-process GLiNER runtime.
    sentinel = object()
    captured: dict[str, object] = {}

    def _fake_anonymizer(**kwargs: object) -> object:
        captured.update(kwargs)
        return sentinel

    monkeypatch.setattr(worker_module, "Anonymizer", _fake_anonymizer)

    def _must_not_run(**kwargs: object) -> object:
        raise AssertionError("in-process GLiNER must not be built on the gateway path")

    monkeypatch.setattr(worker_module, "build_gliner_anonymizer", _must_not_run)

    result = worker_module._make_anonymizer(
        model_configs_yaml="model_configs: []",
        dd_providers=None,
        artifact_path=Path("/scratch/preview"),
        use_in_process_detector=False,
    )
    assert result is sentinel
    assert captured["artifact_path"] == Path("/scratch/preview")


@pytest.mark.asyncio
async def test_preview_function_resets_request_log_callback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_worker(
        send_frame: Callable[[BaseModel], None],
        *args: object,
        **kwargs: object,
    ) -> None:
        send_frame(LogFrame(level="info", message="generated"))

    igw_lookup = AsyncMock(return_value=None)
    monkeypatch.setattr(context_module, "make_model_provider_registry", igw_lookup)
    monkeypatch.setattr(worker_module, "_make_preview", fake_worker)
    # The GLiNER detector weights are ensured out-of-band; stub readiness so the
    # test stays focused on preview frame/callback behavior.
    monkeypatch.setattr(preview_module, "ensure_gliner_fileset_async", AsyncMock(return_value=None))
    monkeypatch.setattr(preview_module, "is_gliner_cached", lambda: True)
    async_sdk = AsyncMock(spec=AsyncNemoClient)

    frames = [
        frame
        async for frame in PreviewFunction().run(
            _preview_spec(),
            ctx=FunctionContext(workspace="team-a"),
            async_sdk=async_sdk,
        )
    ]

    igw_lookup.assert_awaited_once()
    assert igw_lookup.await_args is not None
    assert igw_lookup.await_args.kwargs["client"] is async_sdk
    assert [frame.model_dump()["kind"] for frame in frames] == ["progress", "log", "done"]
    assert request_callback_cvar.get() is None


@pytest.mark.asyncio
async def test_preview_function_reports_preparing_models_before_the_library_starts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stub_preview_dependencies(monkeypatch, providers=None)
    monkeypatch.setattr(worker_module, "_make_preview", lambda *args, **kwargs: None)

    frames = await _collect(_preview_spec())

    first = frames[0]
    assert isinstance(first, ProgressFrame)
    assert first.event == "stage_changed"
    assert first.stage == "Preparing models"


@pytest.mark.asyncio
async def test_preview_function_emits_error_frame_when_model_download_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    igw_lookup = AsyncMock(return_value=None)
    monkeypatch.setattr(context_module, "make_model_provider_registry", igw_lookup)
    monkeypatch.setattr(preview_module, "ensure_gliner_fileset_async", AsyncMock(return_value=None))
    # Cold cache + a failing download: the stream must surface an Error frame, not die silently.
    monkeypatch.setattr(preview_module, "is_gliner_cached", lambda: False)

    def _boom(_base_url: str) -> None:
        raise RuntimeError("files unreachable")

    monkeypatch.setattr(preview_module, "prewarm_gliner_cache", _boom)

    frames = [
        frame
        async for frame in PreviewFunction().run(
            _preview_spec(),
            ctx=FunctionContext(workspace="team-a"),
            async_sdk=AsyncMock(spec=AsyncNemoClient),
        )
    ]

    # A started model_download frame, an error log, then the Error frame. There is no
    # duplicate info LogFrame for the started message (callers get it from the
    # model_download frame itself).
    kinds = [frame.model_dump()["kind"] for frame in frames]
    assert kinds == ["model_download", "log", "error"]
    # The raw exception text (which may carry a path/connection detail) must NOT leak
    # into the client-facing frames; a fixed message + reason code is sent instead.
    error_frame = frames[-1].model_dump()
    assert "files unreachable" not in error_frame["message"]
    assert error_frame["message"] == "Failed to download the PII detector model."
    assert error_frame["details"]["type"] == "ModelDownloadError"


@pytest.mark.asyncio
async def test_preview_function_rejects_selected_models_without_model_configs() -> None:
    spec = _preview_spec().model_copy(
        update={
            "model_configs": None,
            "selected_models": SelectedModelsOverrides(detection={"entity_detector": "detector"}),
        }
    )

    with pytest.raises(AnonymizerInvalidConfigError, match="selected_models requires model_configs"):
        [
            frame
            async for frame in PreviewFunction().run(
                spec,
                ctx=FunctionContext(workspace="team-a"),
                async_sdk=AsyncMock(spec=AsyncNemoClient),
            )
        ]


@pytest.mark.asyncio
async def test_preview_submit_requires_model_configs() -> None:
    with pytest.raises(AnonymizerInvalidConfigError, match="model_configs are required"):
        [
            frame
            async for frame in PreviewFunction().run(
                _preview_spec().model_copy(update={"model_configs": None}),
                ctx=FunctionContext(workspace="team-a"),
                async_sdk=AsyncMock(spec=AsyncNemoClient),
            )
        ]


def _stub_preview_dependencies(monkeypatch: pytest.MonkeyPatch, *, providers: list[DDModelProvider] | None) -> None:
    registry = None if providers is None else SimpleNamespace(providers=providers)
    monkeypatch.setattr(context_module, "make_model_provider_registry", AsyncMock(return_value=registry))
    monkeypatch.setattr(preview_module, "ensure_gliner_fileset_async", AsyncMock(return_value=None))
    monkeypatch.setattr(preview_module, "is_gliner_cached", lambda: True)


async def _collect(spec: PreviewSpec) -> list[BaseModel]:
    return [
        frame
        async for frame in PreviewFunction().run(
            spec,
            ctx=FunctionContext(workspace="team-a"),
            async_sdk=AsyncMock(spec=AsyncNemoClient),
        )
    ]


@pytest.mark.asyncio
async def test_preview_function_rejects_local_input_before_streaming(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stub_preview_dependencies(monkeypatch, providers=[DDModelProvider(name="provider", endpoint="http://gateway/v1")])
    monkeypatch.setattr(preview_module, "check_models", AsyncMock(return_value=ModelCheckResult()))
    spec = _preview_spec()
    spec = spec.model_copy(update={"data": spec.data.model_copy(update={"source": "data.csv"})})

    with pytest.raises(AnonymizerInvalidConfigError, match="is a local path"):
        await _collect(spec)


@pytest.mark.asyncio
async def test_preview_function_reports_input_preparation_failure_as_error_frame(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stub_preview_dependencies(monkeypatch, providers=[DDModelProvider(name="provider", endpoint="http://gateway/v1")])
    monkeypatch.setattr(preview_module, "check_models", AsyncMock(return_value=ModelCheckResult()))
    monkeypatch.setattr(
        context_module.AnonymizerContext,
        "prepare_input",
        AsyncMock(
            side_effect=AnonymizerInvalidConfigError("Fileset input 'default/data#a.csv' resolved to a directory")
        ),
    )
    monkeypatch.setattr(worker_module, "_make_preview", _must_not_run_worker)

    frames = await _collect(_preview_spec())

    assert [frame.model_dump()["kind"] for frame in frames] == ["log", "log", "error"]
    error_frame = frames[-1].model_dump()
    assert "resolved to a directory" in error_frame["message"]
    assert error_frame["details"]["type"] == "AnonymizerInvalidConfigError"


@pytest.mark.asyncio
async def test_preview_function_fails_fast_when_model_provider_is_unreachable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stub_preview_dependencies(monkeypatch, providers=[DDModelProvider(name="provider", endpoint="http://gateway/v1")])
    monkeypatch.setattr(
        preview_module,
        "check_models",
        AsyncMock(
            return_value=ModelCheckResult(
                unreachable=[ModelIssue(model="test/model", provider="provider", reason="the connection failed")]
            )
        ),
    )
    monkeypatch.setattr(worker_module, "_make_preview", _must_not_run_worker)

    frames = await _collect(_preview_spec())

    assert [frame.model_dump()["kind"] for frame in frames] == ["log", "log", "error"]
    error_frame = frames[-1].model_dump()
    assert error_frame["details"]["type"] == "ModelProviderUnreachable"
    assert "'provider'" in error_frame["message"]


@pytest.mark.asyncio
async def test_preview_function_warns_and_continues_on_model_warning(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stub_preview_dependencies(monkeypatch, providers=[DDModelProvider(name="provider", endpoint="http://gateway/v1")])
    monkeypatch.setattr(
        preview_module,
        "check_models",
        AsyncMock(
            return_value=ModelCheckResult(
                warnings=[ModelIssue(model="test/model", provider="provider", reason="no response within 30 seconds")]
            )
        ),
    )
    monkeypatch.setattr(worker_module, "_make_preview", lambda *args, **kwargs: None)

    frames = await _collect(_preview_spec())

    warnings = [frame for frame in frames if isinstance(frame, LogFrame) and frame.level == "warning"]
    assert len(warnings) == 1
    assert "'test/model'" in warnings[0].message
    assert frames[-1].model_dump()["kind"] == "done"


@pytest.mark.asyncio
async def test_preview_function_reports_each_finished_model_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_worker(send_frame: Callable[[BaseModel], None], *args: object, **kwargs: object) -> None:
        emit_token_usage_event(
            TokenUsageEvent(model_alias="detector", model_name="test/model", input_tokens=1, output_tokens=1)
        )

    _stub_preview_dependencies(monkeypatch, providers=None)
    monkeypatch.setattr(worker_module, "_make_preview", fake_worker)

    frames = await _collect(_preview_spec())

    progress = next(
        frame for frame in frames if isinstance(frame, ProgressFrame) and frame.event == "model_call_finished"
    )
    assert progress.model == "test/model (provider)"
    assert progress.model_calls_completed == 1
    assert request_model_call_cvar.get() is None


@pytest.mark.asyncio
async def test_preview_function_sends_waiting_frame_while_idle(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def slow_worker(send_frame: Callable[[BaseModel], None], *args: object, **kwargs: object) -> None:
        send_frame(LogFrame(level="info", message="Running entity detection"))
        time.sleep(0.3)

    _stub_preview_dependencies(monkeypatch, providers=None)
    monkeypatch.setattr(worker_module, "_make_preview", slow_worker)
    monkeypatch.setattr(progress_module, "PROGRESS_IDLE_SECONDS", 0.1)
    monkeypatch.setattr(progress_module, "PROGRESS_POLL_SECONDS", 0.05)

    frames = await _collect(_preview_spec())

    waiting = [frame for frame in frames if isinstance(frame, ProgressFrame) and frame.event == "waiting"]
    assert waiting
    assert waiting[0].stage == "Running entity detection"
    assert frames[-1].model_dump()["kind"] == "done"


@pytest.mark.asyncio
async def test_preview_function_defaults_model_timeout_but_keeps_caller_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: list[dd.ModelConfig] = []
    build_yaml = preview_module.build_model_configs_yaml

    def capture_yaml(*, model_configs: list[dd.ModelConfig], selected_models: SelectedModelsOverrides | None) -> str:
        captured.extend(model_configs)
        return build_yaml(model_configs=model_configs, selected_models=selected_models)

    _stub_preview_dependencies(monkeypatch, providers=None)
    monkeypatch.setattr(preview_module, "build_model_configs_yaml", capture_yaml)
    monkeypatch.setattr(worker_module, "_make_preview", lambda *args, **kwargs: None)
    spec = _preview_spec().model_copy(
        update={
            "model_configs": [
                dd.ModelConfig(alias="detector", model="test/model", provider="provider"),
                dd.ModelConfig.model_validate(
                    {
                        "alias": "validator",
                        "model": "test/model",
                        "provider": "provider",
                        "inference_parameters": {"timeout": 600},
                    }
                ),
            ]
        }
    )

    await _collect(spec)

    timeouts = {config.alias: config.inference_parameters.timeout for config in captured}
    assert timeouts == {"detector": preview_module.PREVIEW_MODEL_TIMEOUT_SECONDS, "validator": 600}


def _must_not_run_worker(*args: object, **kwargs: object) -> None:
    raise AssertionError("the preview worker should not run when a provider is unreachable")
