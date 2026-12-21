# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import contextlib
import copy
import json
from collections.abc import Callable, Generator
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import MagicMock, patch

import httpx
import pytest
import yaml
from nemo_helix_plugin.client.client import NemoClient
from nemo_helix_plugin.errors import LocalRunError
from nemo_helix_plugin.job_context import JobContext
from nemo_helix_plugin.jobs.exceptions import (
    HelixJobCompilationError,
    HelixJobDependencyUnavailableError,
)
from nemo_helix_plugin.jobs.execution_profiles import (
    DockerJobExecutionProfile,
    DockerJobExecutionProfileConfig,
    KubernetesJobExecutionProfile,
    KubernetesJobExecutionProfileConfig,
    SubprocessJobExecutionProfile,
)
from nemo_helix_plugin.refs import FilesetRef
from nemo_optimization.backends.protocol import (
    OptimizationBackendCapabilities,
    OptimizationPhase,
    OptimizationPhaseRequest,
    OptimizationPhaseResult,
    OptimizationPhaseStatus,
)
from nemo_optimization.jobs.optimize import OptimizeJob
from nemo_optimization.schemas.optimize import FILESET_REQUIRED, OptimizeSpec, OptimizeSubmitSpec
from pydantic import ValidationError

FABRIC_AGENT = {
    "schema_version": "fabric.agent/v1alpha1",
    "metadata": {"name": "hermes-optimize-demo"},
}
MINIMAL_CONFIG = {"optimizer": {"numeric": {"enabled": True}}}

SUBPROCESS_PROFILE = SubprocessJobExecutionProfile(profile="default")
CPU_PROFILE = DockerJobExecutionProfile(provider="cpu", profile="default", config=DockerJobExecutionProfileConfig())


def write_config(directory: Path, config: dict[str, Any], name: str = "optimize.yml") -> str:
    """Write *config* into *directory* and return its absolute path."""
    path = directory / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(config))
    return str(path)


@contextlib.contextmanager
def profiles(*execution_profiles: Any) -> Generator[None, None, None]:
    """Patch the Jobs client so ``compile`` sees exactly *execution_profiles*."""

    async def _get_execution_profiles() -> Any:
        return SimpleNamespace(data=lambda: list(execution_profiles))

    client = MagicMock()
    client.get_execution_profiles = _get_execution_profiles
    with patch("nemo_helix_plugin.jobs.executor.client_from_platform", return_value=client):
        yield


async def compile_spec(spec: OptimizeSpec, *, workspace: str = "default", profile: str | None = None) -> Any:
    return await OptimizeJob.compile(
        workspace=workspace,
        spec=spec,
        entity_client=MagicMock(),
        job_name=None,
        async_sdk=MagicMock(),
        profile=profile,
    )


def staged_spec(**overrides: Any) -> OptimizeSpec:
    return OptimizeSpec.model_validate(
        {"optimize_config": "optimize.yml", "optimize_config_fileset": "default/opt-bundle", **overrides}
    )


def test_declares_the_config_tuning_strategy() -> None:
    strategy = OptimizeJob.nemo_agent_optimization_strategy
    assert (strategy.name, strategy.requires_config) == ("config-tuning", True)
    assert strategy.title


# ---------------------------------------------------------------------------
# compile — fileset requirement
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_compile_stamps_the_fileset_ref_into_the_step_config() -> None:
    with profiles(SUBPROCESS_PROFILE):
        platform_spec = await compile_spec(staged_spec(), workspace="staging")

    step = next(iter(platform_spec["steps"]))
    assert step["name"] == "optimize"
    assert step["config"]["workspace"] == "staging"
    assert step["config"]["optimize_config_fileset"] == "default/opt-bundle"
    assert step["config"]["optimize_config"] == "optimize.yml"


@pytest.mark.asyncio
async def test_compile_requires_a_staged_fileset() -> None:
    spec = OptimizeSpec(optimize_config="/abs/optimize.yml")
    with pytest.raises(HelixJobCompilationError, match="prepare-fileset"):
        await compile_spec(spec)


def test_spec_rejects_absolute_config_alongside_a_fileset() -> None:
    with pytest.raises(ValidationError, match="relative to the fileset root"):
        OptimizeSpec(optimize_config="/abs/optimize.yml", optimize_config_fileset=FilesetRef("opt-bundle"))


@pytest.mark.parametrize(
    "config_path",
    [
        "/abs/optimize.yml",
        "../escape.yml",
        "configs/../escape.yml",
        "~/optimize.yml",
        "C:\\bundle\\optimize.yml",
        "\\\\server\\share\\optimize.yml",
        "\\optimize-chatonly.yaml",
    ],
)
def test_spec_rejects_config_paths_that_escape_the_fileset(config_path: str) -> None:
    with pytest.raises(ValidationError, match="relative to the fileset root"):
        OptimizeSpec(optimize_config=config_path, optimize_config_fileset=FilesetRef("opt-bundle"))


def test_spec_rejects_a_malformed_fileset_ref() -> None:
    with pytest.raises(ValidationError, match="'name' or 'workspace/name'"):
        OptimizeSpec(optimize_config="optimize.yml", optimize_config_fileset=FilesetRef("ws/fs/extra"))


def test_spec_requires_a_config_location() -> None:
    with pytest.raises(ValidationError):
        OptimizeSpec.model_validate({})


def test_submit_spec_requires_fileset_for_remote_requests() -> None:
    with pytest.raises(ValidationError, match="prepare-fileset") as missing:
        OptimizeSubmitSpec.model_validate({"optimize_config": "optimize.yml"})
    assert FILESET_REQUIRED in str(missing.value)

    with pytest.raises(ValidationError, match="prepare-fileset") as explicit_none:
        OptimizeSubmitSpec.model_validate({"optimize_config": "optimize.yml", "optimize_config_fileset": None})
    assert FILESET_REQUIRED in str(explicit_none.value)


def test_submit_spec_allows_missing_fileset_for_local_scheduler() -> None:
    spec = OptimizeSubmitSpec.model_validate({"optimize_config": "/abs/optimize.yml"}, context={"is_local": True})

    assert spec.optimize_config == "/abs/optimize.yml"
    assert spec.optimize_config_fileset is None


# ---------------------------------------------------------------------------
# compile — executor selection
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_compile_prefers_the_subprocess_profile() -> None:
    with profiles(SUBPROCESS_PROFILE, CPU_PROFILE):
        platform_spec = await compile_spec(staged_spec())

    executor = next(iter(platform_spec["steps"]))["executor"]
    assert executor["provider"] == "subprocess"
    assert executor["profile"] == "default"
    assert executor["command"] == ["python", "-m", "nemo_optimization.tasks.optimize"]


@pytest.mark.asyncio
async def test_compile_leaves_the_default_cpu_task_image_to_jobs() -> None:
    with profiles(CPU_PROFILE):
        platform_spec = await compile_spec(staged_spec())

    executor = next(iter(platform_spec["steps"]))["executor"]
    assert executor["provider"] == "cpu"
    assert executor["profile"] == "default"
    assert executor["container"]["image"] is None
    assert [*executor["container"]["entrypoint"], *executor["container"]["command"]] == [
        "python",
        "-m",
        "nemo_optimization.tasks.optimize",
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "hermes_profile",
    [
        DockerJobExecutionProfile(
            provider="cpu",
            profile="hermes",
            config=DockerJobExecutionProfileConfig(default_task_image="registry.example/nhx-tasks:hermes"),
        ),
        KubernetesJobExecutionProfile(
            provider="cpu",
            profile="hermes",
            config=KubernetesJobExecutionProfileConfig(default_task_image="registry.example/nhx-tasks:hermes"),
        ),
    ],
)
async def test_compile_defers_image_selection_for_the_requested_cpu_profile(
    hermes_profile: DockerJobExecutionProfile | KubernetesJobExecutionProfile,
) -> None:
    with profiles(SUBPROCESS_PROFILE, CPU_PROFILE, hermes_profile):
        platform_spec = await compile_spec(staged_spec(), profile="hermes")

    executor = platform_spec.model_dump(mode="json", exclude_none=True)["steps"][0]["executor"]
    assert executor["provider"] == "cpu"
    assert executor["profile"] == "hermes"
    assert "image" not in executor["container"]


@pytest.mark.asyncio
async def test_compile_reports_available_profiles_when_none_match() -> None:
    with profiles(DockerJobExecutionProfile(provider="gpu", profile="a100", config=DockerJobExecutionProfileConfig())):
        with pytest.raises(HelixJobCompilationError, match=r"Available profiles: \['gpu/a100'\]"):
            await compile_spec(staged_spec())


@pytest.mark.asyncio
async def test_compile_is_retryable_when_jobs_is_unreachable() -> None:
    import httpx
    from nemo_helix_plugin.client.errors import NemoTransportError

    async def _boom() -> Any:
        raise NemoTransportError(httpx.ConnectError("connection refused", request=httpx.Request("GET", "http://x")))

    client = MagicMock()

    client.get_execution_profiles = _boom
    with (
        patch("nemo_helix_plugin.jobs.executor.client_from_platform", return_value=client),
        pytest.raises(HelixJobDependencyUnavailableError, match="temporarily unavailable"),
    ):
        await compile_spec(staged_spec())


# ---------------------------------------------------------------------------
# run — local (absolute path) mode
# ---------------------------------------------------------------------------


def test_run_dispatches_a_local_fabric_config(tmp_path: Path, ctx: JobContext) -> None:
    optimize_config = write_config(tmp_path, {**FABRIC_AGENT, **MINIMAL_CONFIG})

    with patch(
        "nemo_optimization.jobs.optimize.OptimizeRouter.dispatch", return_value={"status": "completed"}
    ) as dispatch:
        result = OptimizeJob().run({"optimize_config": optimize_config, "workspace": "default"}, ctx=ctx)

    assert result["status"] == "completed"
    kwargs = dispatch.call_args.kwargs
    assert kwargs["agent_config"] is None
    assert kwargs["optimize_config"]["optimizer"]["numeric"]["enabled"] is True


def test_run_uses_workspace_from_spec_for_absolute_config_without_fileset(tmp_path: Path, ctx: JobContext) -> None:
    optimize_config = write_config(tmp_path, {**FABRIC_AGENT, **MINIMAL_CONFIG})
    observed: dict[str, str] = {}

    def _preflight(*args: Any, workspace: str, **kwargs: Any) -> None:
        del args, kwargs
        observed["workspace"] = workspace

    with (
        patch("nemo_optimization.jobs.optimize.preflight_validate_llm_models", side_effect=_preflight),
        patch("nemo_optimization.jobs.optimize.OptimizeRouter.dispatch", return_value={"status": "completed"}),
    ):
        result = OptimizeJob().run({"optimize_config": optimize_config, "workspace": "research"}, ctx=ctx)

    assert result["status"] == "completed"
    assert observed["workspace"] == "research"


def test_run_leaves_the_working_directory_alone_in_local_mode(tmp_path: Path, ctx: JobContext) -> None:
    optimize_config = write_config(tmp_path, MINIMAL_CONFIG)
    cwd = Path.cwd()
    observed: dict[str, Path] = {}

    def _dispatch(**kwargs: Any) -> dict[str, Any]:
        observed["cwd"] = Path.cwd()
        return {"status": "completed"}

    with patch("nemo_optimization.jobs.optimize.OptimizeRouter.dispatch", side_effect=_dispatch):
        OptimizeJob().run({"optimize_config": optimize_config, "workspace": "default"}, ctx=ctx)

    assert observed["cwd"] == cwd


def test_run_expands_env_vars_in_the_config(tmp_path: Path, ctx: JobContext, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPTIMIZE_TEST_MODEL", "demo-model")
    optimize_config = write_config(tmp_path, {"models": {"default": {"model": "${OPTIMIZE_TEST_MODEL}"}}})

    with patch(
        "nemo_optimization.jobs.optimize.OptimizeRouter.dispatch", return_value={"status": "completed"}
    ) as dispatch:
        OptimizeJob().run({"optimize_config": optimize_config, "workspace": "default"}, ctx=ctx)

    assert dispatch.call_args.kwargs["optimize_config"]["models"]["default"]["model"] == "demo-model"


def test_run_resolves_platform_agent_before_dispatch(
    tmp_path: Path, ctx: JobContext, make_platform_client: Callable[..., NemoClient]
) -> None:
    optimize_config = write_config(tmp_path, MINIMAL_CONFIG)

    platform_agent = {
        "config_format": "nemo-agents-spec-v1",
        "name": "react-agent",
        "default_harness": "hermes",
        "harnesses": {
            "hermes": {
                "kind": "hermes",
                "model": {
                    "provider": "openai",
                    "model": "demo-model",
                    "base_url": "http://localhost:8080/apis/inference-gateway/v2/workspaces/default/openai/-/v1",
                    "api_key_env": "NEMO_AGENTS_IGW_API_KEY",
                },
                "settings": {"max_tokens": 256, "reasoning_config": {"effort": "none"}},
            }
        },
        "instructions": {"system": {"content": "Be brief."}},
        "environment": {"provider": "local", "workspace": "./workspace", "artifacts": "./artifacts"},
        "models": {
            "judge": {
                "provider": "openai",
                "model": "demo-model",
                "base_url": "http://localhost:8080/apis/inference-gateway/v2/workspaces/default/openai/-/v1",
                "api_key_env": "NEMO_AGENTS_IGW_API_KEY",
            }
        },
    }

    def _serve_agent(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert request.url.path == "/apis/agents/v2/workspaces/default/agents/react-agent"
        return httpx.Response(200, json={"name": "react-agent", "workspace": "default", "config": platform_agent})

    with patch(
        "nemo_optimization.jobs.optimize.OptimizeRouter.dispatch", return_value={"status": "completed"}
    ) as dispatch:
        OptimizeJob().run(
            {"optimize_config": optimize_config, "workspace": "default", "agent": "react-agent"},
            ctx=ctx,
            sdk=make_platform_client(_serve_agent),
        )

    agent_config = dispatch.call_args.kwargs["agent_config"]
    assert agent_config["schema_version"] == "fabric.agent/v1alpha1"
    assert agent_config["harness"]["adapter_id"] == "nvidia.fabric.hermes"
    assert agent_config["models"]["default"]["model"] == "demo-model"
    assert agent_config["models"]["judge"]["model"] == "demo-model"


def test_run_rejects_endpoint_agent(tmp_path: Path, ctx: JobContext) -> None:
    optimize_config = write_config(tmp_path, MINIMAL_CONFIG)

    with pytest.raises(LocalRunError, match="Endpoint URL / URI optimize mode has been removed"):
        OptimizeJob().run(
            {"optimize_config": optimize_config, "workspace": "default", "agent": "http://localhost:8080"},
            ctx=ctx,
        )


# ---------------------------------------------------------------------------
# run — staged (fileset) mode
# ---------------------------------------------------------------------------


@contextlib.contextmanager
def bundle_sdk(
    bundle: dict[str, str] | None = None,
    *,
    downloaded: dict[str, Any] | None = None,
    uploaded: dict[str, Any] | None = None,
) -> Generator[NemoClient, None, None]:
    """Patch fileset staging helpers so typed-manager calls materialize *bundle*."""

    bundle = bundle or {}
    sdk = MagicMock(spec=NemoClient)
    files_client = MagicMock()

    def _manager(
        _files_client: object,
        *,
        workspace: str,
        fileset: str,
        ensure_fileset_exists: bool,
    ) -> object:
        del _files_client

        class _StubManager:
            def validate_storage(self) -> None:
                pass

            def download_from_url(self, _url: str, local_dir: str | Path | None = None) -> Any:
                assert local_dir is not None
                if downloaded is not None:
                    downloaded.update(fileset=fileset, workspace=workspace)
                root = Path(local_dir)
                root.mkdir(parents=True, exist_ok=True)
                for relative, contents in bundle.items():
                    target = root / relative
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_text(contents)
                return SimpleNamespace(path=root, tmp_dir=root)

            def upload(
                self,
                *,
                local_path: Path,
                remote_path: str,
                ignore_patterns: list[str] | str | None = None,
            ) -> str:
                del ignore_patterns
                if uploaded is not None:
                    uploaded.update(
                        local_path=local_path,
                        remote_path=remote_path,
                        fileset=fileset,
                        workspace=workspace,
                        auto_create=ensure_fileset_exists,
                        names=sorted(p.name for p in local_path.rglob("*") if p.is_file()),
                    )
                return f"{workspace}/{fileset}"

        return _StubManager()

    with (
        patch("nemo_agents_plugin.jobs.fileset_io.FilesClient.from_client", return_value=files_client),
        patch("nemo_agents_plugin.jobs.fileset_io._fileset_manager", side_effect=_manager),
    ):
        yield cast(NemoClient, sdk)


def test_run_stages_the_config_from_the_fileset(ctx: JobContext) -> None:
    downloaded: dict[str, Any] = {}

    with (
        bundle_sdk({"configs/optimize.yml": yaml.safe_dump(MINIMAL_CONFIG)}, downloaded=downloaded) as sdk,
        patch(
            "nemo_optimization.jobs.optimize.OptimizeRouter.dispatch", return_value={"status": "completed"}
        ) as dispatch,
    ):
        result = OptimizeJob().run(
            {
                "optimize_config": "configs/optimize.yml",
                "optimize_config_fileset": "default/opt-bundle",
                "workspace": "default",
            },
            ctx=ctx,
            sdk=sdk,
        )

    assert result["status"] == "completed"
    assert downloaded == {"fileset": "opt-bundle", "workspace": "default"}
    assert dispatch.call_args.kwargs["optimize_config"]["optimizer"]["numeric"]["enabled"] is True


def test_run_resolves_relative_assets_against_the_staged_bundle(ctx: JobContext) -> None:
    """Relative dataset / base_dir entries must resolve inside the download, not the task's cwd."""
    config = {
        **MINIMAL_CONFIG,
        "eval": {
            "general": {"dataset": {"file_path": "data/rows.json"}},
            "fabric": {"base_dir": "."},
        },
    }
    observed: dict[str, Any] = {}

    def _dispatch(**kwargs: Any) -> dict[str, Any]:
        dataset = kwargs["optimize_config"]["eval"]["general"]["dataset"]["file_path"]
        observed["rows"] = json.loads(Path(dataset).read_text())
        observed["cwd"] = Path.cwd()
        return {"status": "completed"}

    cwd = Path.cwd()
    with (
        bundle_sdk(
            {
                "optimize.yml": yaml.safe_dump(config),
                "data/rows.json": json.dumps([{"question": "q", "answer": "a"}]),
            }
        ) as sdk,
        patch("nemo_optimization.jobs.optimize.OptimizeRouter.dispatch", side_effect=_dispatch),
    ):
        OptimizeJob().run(
            {
                "optimize_config": "optimize.yml",
                "optimize_config_fileset": "opt-bundle",
                "workspace": "default",
            },
            ctx=ctx,
            sdk=sdk,
        )

    assert observed["rows"] == [{"question": "q", "answer": "a"}]
    assert observed["cwd"] != cwd
    # The chdir is undone even though the study ran inside it.
    assert Path.cwd() == cwd


def test_run_restores_the_working_directory_when_the_study_raises(ctx: JobContext) -> None:
    cwd = Path.cwd()

    with (
        bundle_sdk({"optimize.yml": yaml.safe_dump(MINIMAL_CONFIG)}) as sdk,
        patch("nemo_optimization.jobs.optimize.OptimizeRouter.dispatch", side_effect=RuntimeError("study blew up")),
        pytest.raises(RuntimeError, match="study blew up"),
    ):
        OptimizeJob().run(
            {
                "optimize_config": "optimize.yml",
                "optimize_config_fileset": "opt-bundle",
                "workspace": "default",
            },
            ctx=ctx,
            sdk=sdk,
        )

    assert Path.cwd() == cwd


def test_run_rejects_a_staged_config_missing_from_the_fileset(ctx: JobContext) -> None:
    with (
        bundle_sdk({"other.yml": yaml.safe_dump(MINIMAL_CONFIG)}) as sdk,
        pytest.raises(FileNotFoundError, match="was not found in fileset"),
    ):
        OptimizeJob().run(
            {
                "optimize_config": "optimize.yml",
                "optimize_config_fileset": "opt-bundle",
                "workspace": "default",
            },
            ctx=ctx,
            sdk=sdk,
        )


def test_run_rejects_a_staged_config_without_an_sdk(ctx: JobContext) -> None:
    with pytest.raises(LocalRunError, match="requires a sync platform client"):
        OptimizeJob().run(
            {
                "optimize_config": "optimize.yml",
                "optimize_config_fileset": "opt-bundle",
                "workspace": "default",
            },
            ctx=ctx,
        )


# ---------------------------------------------------------------------------
# run — dataset staged from its own fileset
# ---------------------------------------------------------------------------


def _config_with_dataset(dataset: Any) -> dict[str, Any]:
    return {
        **MINIMAL_CONFIG,
        "eval": {"general": {"dataset": dataset, "max_concurrency": 1}},
    }


def test_run_stages_dataset_from_fileset_ref(tmp_path: Path, ctx: JobContext) -> None:
    downloaded: dict[str, Any] = {}
    optimize_config = write_config(tmp_path, _config_with_dataset({"file_path": "default/evals#rows.json"}))

    with (
        bundle_sdk({"rows.json": '[{"question": "q", "answer": "a"}]'}, downloaded=downloaded) as sdk,
        patch(
            "nemo_optimization.jobs.optimize.OptimizeRouter.dispatch", return_value={"status": "completed"}
        ) as dispatch,
    ):
        OptimizeJob().run(
            {"optimize_config": optimize_config, "workspace": "default"},
            ctx=ctx,
            sdk=sdk,
        )

    assert downloaded == {"fileset": "evals", "workspace": "default"}
    staged = dispatch.call_args.kwargs["optimize_config"]["eval"]["general"]["dataset"]["file_path"]
    assert staged.endswith("rows.json")
    assert Path(staged).is_absolute()
    # Sibling keys survive the rewrite.
    assert dispatch.call_args.kwargs["optimize_config"]["eval"]["general"]["max_concurrency"] == 1


def test_run_leaves_plain_dataset_path_untouched(tmp_path: Path, ctx: JobContext) -> None:
    optimize_config = write_config(tmp_path, _config_with_dataset({"file_path": "/data/rows.json"}))

    with patch(
        "nemo_optimization.jobs.optimize.OptimizeRouter.dispatch", return_value={"status": "completed"}
    ) as dispatch:
        OptimizeJob().run({"optimize_config": optimize_config, "workspace": "default"}, ctx=ctx)

    dataset = dispatch.call_args.kwargs["optimize_config"]["eval"]["general"]["dataset"]
    assert dataset == {"file_path": "/data/rows.json"}


# ---------------------------------------------------------------------------
# run — publishing study artifacts
# ---------------------------------------------------------------------------


def _write_study_artifacts(ctx: JobContext) -> Path:
    """Stand in for what a backend leaves behind under <persistent>/results."""
    artifacts = ctx.storage.persistent / "results" / "optimizer_results"
    artifacts.mkdir(parents=True)
    (artifacts / "study_summary.json").write_text('{"status": "completed"}')
    (artifacts / "optimized_config.yml").write_text("optimizer: {}\n")
    return artifacts


def test_run_publishes_results_to_fileset(tmp_path: Path, ctx: JobContext) -> None:
    uploaded: dict[str, Any] = {}
    optimize_config = write_config(tmp_path, MINIMAL_CONFIG)

    def _dispatch(**kwargs: Any) -> dict[str, Any]:
        _write_study_artifacts(ctx)
        return {"status": "completed", "best_trial": 3}

    with (
        bundle_sdk(uploaded=uploaded) as sdk,
        patch("nemo_optimization.jobs.optimize.OptimizeRouter.dispatch", side_effect=_dispatch),
    ):
        result = OptimizeJob().run(
            {"optimize_config": optimize_config, "workspace": "default", "output": "tuned-results"},
            ctx=ctx,
            sdk=sdk,
        )

    assert uploaded["fileset"] == "tuned-results"
    assert uploaded["workspace"] == "default"
    assert uploaded["auto_create"] is True
    assert uploaded["local_path"] == ctx.storage.persistent / "results"
    assert uploaded["remote_path"] == ""
    assert uploaded["names"] == ["optimized_config.yml", "study_summary.json"]
    # The study's own summary survives alongside the new pointer.
    assert result["best_trial"] == 3
    assert result["output"] == {"type": "fileset", "fileset": "default/tuned-results"}


def test_run_publishes_results_to_local_dir(tmp_path: Path, ctx: JobContext) -> None:
    dest = tmp_path / "published"
    optimize_config = write_config(tmp_path, MINIMAL_CONFIG)

    def _dispatch(**kwargs: Any) -> dict[str, Any]:
        _write_study_artifacts(ctx)
        return {"status": "completed"}

    with patch("nemo_optimization.jobs.optimize.OptimizeRouter.dispatch", side_effect=_dispatch):
        result = OptimizeJob().run(
            {"optimize_config": optimize_config, "workspace": "default", "output": str(dest)},
            ctx=ctx,
        )

    assert (dest / "optimizer_results" / "study_summary.json").is_file()
    assert result["output"] == {"type": "local_dir", "path": str(dest.resolve())}


def test_run_publishes_staged_results_after_leaving_the_bundle(ctx: JobContext, tmp_path: Path) -> None:
    """Publishing happens outside the chdir, so a relative --output lands where the caller meant."""
    dest = tmp_path / "published"

    def _dispatch(**kwargs: Any) -> dict[str, Any]:
        _write_study_artifacts(ctx)
        return {"status": "completed"}

    with (
        bundle_sdk({"optimize.yml": yaml.safe_dump(MINIMAL_CONFIG)}) as sdk,
        patch("nemo_optimization.jobs.optimize.OptimizeRouter.dispatch", side_effect=_dispatch),
    ):
        result = OptimizeJob().run(
            {
                "optimize_config": "optimize.yml",
                "optimize_config_fileset": "opt-bundle",
                "workspace": "default",
                "output": str(dest),
            },
            ctx=ctx,
            sdk=sdk,
        )

    assert (dest / "optimizer_results" / "study_summary.json").is_file()
    assert result["output"] == {"type": "local_dir", "path": str(dest.resolve())}


def test_run_without_output_publishes_nothing(tmp_path: Path, ctx: JobContext) -> None:
    optimize_config = write_config(tmp_path, MINIMAL_CONFIG)

    def _dispatch(**kwargs: Any) -> dict[str, Any]:
        _write_study_artifacts(ctx)
        return {"status": "completed"}

    with patch("nemo_optimization.jobs.optimize.OptimizeRouter.dispatch", side_effect=_dispatch):
        result = OptimizeJob().run({"optimize_config": optimize_config, "workspace": "default"}, ctx=ctx)

    assert result == {"status": "completed"}


def test_run_does_not_publish_when_study_fails(tmp_path: Path, ctx: JobContext) -> None:
    """A crashed study must not leave partial artifacts in the target fileset."""
    uploaded: dict[str, Any] = {}
    optimize_config = write_config(tmp_path, MINIMAL_CONFIG)

    with (
        bundle_sdk(uploaded=uploaded) as sdk,
        patch("nemo_optimization.jobs.optimize.OptimizeRouter.dispatch", side_effect=RuntimeError("study blew up")),
        pytest.raises(RuntimeError, match="study blew up"),
    ):
        OptimizeJob().run(
            {"optimize_config": optimize_config, "workspace": "default", "output": "tuned-results"},
            ctx=ctx,
            sdk=sdk,
        )
    assert uploaded == {}


def test_run_publishes_intermediate_artifacts_when_prompt_phase_fails(
    tmp_path: Path,
    ctx: JobContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    optimize_config = write_config(tmp_path, _multi_phase_config())
    dest = tmp_path / "published"
    calls: list[str] = []

    def _backend(name: str, *, phase: OptimizationPhase):  # noqa: ANN001
        return _JobFakeBackend(name=name, phase=phase, calls=calls, fail_prompt=True)

    monkeypatch.setattr("nemo_optimization.router.require_optimization_backend", _backend)

    result = OptimizeJob().run(
        {"optimize_config": optimize_config, "workspace": "default", "output": str(dest)},
        ctx=ctx,
    )

    assert result["status"] == "failed"
    assert calls == ["numeric", "prompt"]
    published = dest / "optimizer_results"
    assert (published / "optimization_summary.json").is_file()
    assert (published / "phase_results.json").is_file()
    assert (published / "intermediate_numeric_config.yml").is_file()
    assert (published / "intermediate_numeric_payload.json").is_file()
    assert not (published / "final_optimized_config.yml").exists()


@pytest.mark.integration
def test_run_publishes_preflight_failure_when_real_prompt_config_raises(
    tmp_path: Path,
    ctx: JobContext,
) -> None:
    optimize_config = write_config(tmp_path, _multi_phase_config(prompt_overrides={"population_size": 0}))
    dest = tmp_path / "published"

    result = OptimizeJob().run(
        {"optimize_config": optimize_config, "workspace": "default", "output": str(dest)},
        ctx=ctx,
    )

    assert result["status"] == "failed"
    assert [phase["status"] for phase in result["phases"]] == ["skipped", "failed"]
    published = dest / "optimizer_results"
    assert (published / "optimization_summary.json").is_file()
    assert (published / "phase_results.json").is_file()
    assert not (published / "intermediate_numeric_config.yml").exists()
    assert not (published / "intermediate_numeric_payload.json").exists()
    assert (published / "prompt_phase_failure.json").is_file()
    assert not (published / "final_optimized_config.yml").exists()


def test_run_publishes_final_artifacts_when_multi_phase_succeeds(
    tmp_path: Path,
    ctx: JobContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    optimize_config = write_config(tmp_path, _multi_phase_config())
    dest = tmp_path / "published"
    calls: list[str] = []

    def _backend(name: str, *, phase: OptimizationPhase):  # noqa: ANN001
        return _JobFakeBackend(name=name, phase=phase, calls=calls)

    monkeypatch.setattr("nemo_optimization.router.require_optimization_backend", _backend)

    result = OptimizeJob().run(
        {"optimize_config": optimize_config, "workspace": "default", "output": str(dest)},
        ctx=ctx,
    )

    assert result["status"] == "completed"
    assert calls == ["numeric", "prompt"]
    published = dest / "optimizer_results"
    assert (published / "optimization_summary.json").is_file()
    assert (published / "intermediate_numeric_config.yml").is_file()
    assert (published / "final_optimized_config.yml").is_file()
    assert (
        yaml.safe_load((published / "final_optimized_config.yml").read_text(encoding="utf-8"))["instructions"][
            "system"
        ]["content"]
        == "Tuned prompt."
    )


def test_run_rejects_fileset_output_without_sdk(tmp_path: Path, ctx: JobContext) -> None:
    optimize_config = write_config(tmp_path, MINIMAL_CONFIG)

    def _dispatch(**kwargs: Any) -> dict[str, Any]:
        _write_study_artifacts(ctx)
        return {"status": "completed"}

    with (
        patch("nemo_optimization.jobs.optimize.OptimizeRouter.dispatch", side_effect=_dispatch),
        pytest.raises(LocalRunError, match="requires a sync platform client"),
    ):
        OptimizeJob().run(
            {"optimize_config": optimize_config, "workspace": "default", "output": "tuned-results"},
            ctx=ctx,
        )


def test_run_reports_missing_artifacts_on_publish(tmp_path: Path, ctx: JobContext) -> None:
    """A backend that claims success but writes nothing is a bug, not an empty upload."""
    optimize_config = write_config(tmp_path, MINIMAL_CONFIG)

    with (
        patch("nemo_optimization.jobs.optimize.OptimizeRouter.dispatch", return_value={"status": "completed"}),
        pytest.raises(FileNotFoundError, match="wrote no artifacts"),
    ):
        OptimizeJob().run(
            {
                "optimize_config": optimize_config,
                "workspace": "default",
                "output": str(tmp_path / "published"),
            },
            ctx=ctx,
        )


def test_optimize_task_module_is_importable() -> None:
    """Both executors invoke this module by name; a rename must fail here, not in a job."""
    import importlib

    from nemo_optimization.jobs.optimize import OPTIMIZE_TASK_MODULE

    assert importlib.import_module(OPTIMIZE_TASK_MODULE) is not None


class _JobFakeBackend:
    def __init__(
        self,
        *,
        name: str,
        phase: OptimizationPhase,
        calls: list[str],
        fail_prompt: bool = False,
    ) -> None:
        self.name = name
        self.capabilities = OptimizationBackendCapabilities(phases=(phase,))
        self._phase = phase
        self._calls = calls
        self._fail_prompt = fail_prompt

    def run_phase(
        self,
        request: OptimizationPhaseRequest,
        *,
        ctx: JobContext,
        sdk=None,  # noqa: ANN001
    ) -> OptimizationPhaseResult:
        del ctx, sdk
        self._calls.append(request.phase.value)
        payload = copy.deepcopy(request.payload)
        if self._phase is OptimizationPhase.NUMERIC:
            payload["models"]["default"]["temperature"] = 0.4
            return OptimizationPhaseResult(
                phase=OptimizationPhase.NUMERIC,
                backend=self.name,
                status=OptimizationPhaseStatus.COMPLETED,
                optimized_payload=payload,
                summary={"best_params": {"temperature": 0.4}},
                trial_count=2,
                trial_number_offset=request.trial_number_offset,
            )

        if self._fail_prompt:
            return OptimizationPhaseResult(
                phase=OptimizationPhase.PROMPT,
                backend=self.name,
                status=OptimizationPhaseStatus.FAILED,
                optimized_payload=copy.deepcopy(request.payload),
                summary={"error": "prompt failed"},
                trial_count=1,
                trial_number_offset=request.trial_number_offset,
            )
        payload["instructions"]["system"]["content"] = "Tuned prompt."
        return OptimizationPhaseResult(
            phase=OptimizationPhase.PROMPT,
            backend=self.name,
            status=OptimizationPhaseStatus.COMPLETED,
            optimized_payload=payload,
            summary={"best_prompts": {"system_prompt": "Tuned prompt."}},
            trial_count=3,
            trial_number_offset=request.trial_number_offset,
        )

    def validate_phase(
        self,
        request: OptimizationPhaseRequest,
        *,
        ctx: JobContext,
        sdk=None,  # noqa: ANN001
    ) -> None:
        del request, ctx, sdk


def _multi_phase_config(*, prompt_overrides: dict[str, Any] | None = None) -> dict[str, Any]:
    prompt = {"enabled": True, "backend": "ga", "model": "prompt_optimizer"}
    if prompt_overrides:
        prompt.update(prompt_overrides)
    return {
        **FABRIC_AGENT,
        "models": {
            "default": {"provider": "openai", "model": "agent-model", "temperature": 0.0},
            "prompt_optimizer": {
                "provider": "openai",
                "model": "gpt-5-mini",
                "base_url": "https://example.test/v1",
                "api_key_env": "NVIDIA_API_KEY",
            },
        },
        "instructions": {"system": {"content": "Base prompt."}},
        "optimizer": {
            "experiment_id": "exp-job",
            "numeric": {"enabled": True, "backend": "optuna", "n_trials": 2},
            "prompt": prompt,
            "eval_metrics": {"average_score": {"direction": "maximize", "weight": 1.0}},
            "search_space": {
                "temperature": {
                    "type": "fabric",
                    "path": "models.default.temperature",
                    "values": [0.0, 0.4],
                },
                "system_prompt": {
                    "type": "fabric",
                    "path": "instructions.system.content",
                    "is_prompt": True,
                    "purpose": "Answer accurately.",
                },
            },
        },
    }
