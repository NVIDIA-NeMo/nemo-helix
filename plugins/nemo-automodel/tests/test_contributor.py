# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

from collections.abc import Iterable
from typing import Protocol, runtime_checkable

import pytest
from fastapi import FastAPI
from nemo_automodel_plugin.contributor import AutomodelContributor


@runtime_checkable
class _RouteWithPath(Protocol):
    path: str


@runtime_checkable
class _RouteWithEffectiveCandidates(Protocol):
    def effective_candidates(self) -> Iterable[object]: ...


def _route_paths(app: FastAPI) -> set[str]:
    """Collect all route paths, compatible with FastAPI 0.138+ _IncludedRouter."""
    paths: set[str] = set()
    queue: list[object] = list(app.routes)
    while queue:
        route = queue.pop()
        if isinstance(route, _RouteWithPath):
            paths.add(route.path)
        if isinstance(route, _RouteWithEffectiveCandidates):
            queue.extend(route.effective_candidates())
    return paths


def test_contributor_mounts_job_collection() -> None:
    contributor = AutomodelContributor()
    app = FastAPI()
    for spec in contributor.get_routers():
        app.include_router(spec.router, prefix=spec.prefix)

    paths = _route_paths(app)
    assert "/v2/workspaces/{workspace}/automodel/jobs" in paths
    assert "/v2/workspaces/{workspace}/automodel-merge/jobs" in paths
    assert "/v2/workspaces/{workspace}/automodel-merge/jobs/{name}" in paths
    # The merge step cannot pause, so its collection does not mount the pause/resume routes.
    assert not any(path.startswith("/v2/workspaces/{workspace}/automodel-merge/") and "pause" in path for path in paths)


def test_the_merge_router_marks_its_jobs_so_it_cannot_act_on_training_jobs(monkeypatch: pytest.MonkeyPatch) -> None:
    from nemo_automodel_plugin import contributor as contributor_module

    seen: dict[str, object] = {}
    real = contributor_module.add_job_routes

    def spy(job_cls, **kwargs):
        seen[job_cls.__name__] = kwargs.get("job_discriminator")
        return real(job_cls, **kwargs)

    monkeypatch.setattr(contributor_module, "add_job_routes", spy)

    AutomodelContributor().get_routers()

    assert seen["AutomodelMergeJob"] == "automodel-merge"


def test_the_training_router_cannot_act_on_merge_jobs() -> None:
    """Both share one job source: a caller with this backend's job permissions must not reach a merge job."""
    from nemo_automodel_plugin.jobs.jobs import AutomodelJob
    from nhx.customization_common.contributor import base as base_module

    seen: dict[str, object] = {}
    real = base_module.add_job_routes

    def spy(job_cls, **kwargs):
        seen[job_cls.__name__] = kwargs.get("excluded_job_discriminator")
        return real(job_cls, **kwargs)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(base_module, "add_job_routes", spy)
        AutomodelContributor().get_routers()

    assert seen[AutomodelJob.__name__] == "automodel-merge"


def test_contributor_get_cli_exposes_flat_verbs() -> None:
    import typer

    cli = AutomodelContributor().get_cli()
    assert isinstance(cli, typer.Typer)
    assert cli.info.name == "automodel"
    assert not any(g.name == "jobs" for g in cli.registered_groups)
    assert {cmd.name for cmd in cli.registered_commands} == {"explain", "merge"}


def test_contributor_exposes_sdk_resources() -> None:
    from nemo_automodel_plugin.sdk.resources import AsyncAutomodelCustomization, AutomodelCustomization

    sdk = AutomodelContributor().get_sdk_resources()
    assert sdk is not None
    assert sdk.sync_resource is AutomodelCustomization
    assert sdk.async_resource is AsyncAutomodelCustomization


def test_cli_summary_states_what_it_trains_and_where_it_runs() -> None:
    summary = AutomodelContributor().get_cli_summary()
    assert summary is not None
    assert "SFT" in summary.trains and "LoRA" in summary.trains
    assert "volcano_job or kubernetes_job for multi-node" in summary.runs_on
    assert summary.command == "nemo customization automodel --job-json job.json"


def test_summary_and_help_agree_on_multi_node_backends() -> None:
    """The overview must not exclude a backend the detailed help accepts."""
    contributor = AutomodelContributor()
    summary = contributor.get_cli_summary()
    assert summary is not None
    for backend in ("kubernetes_job", "volcano_job"):
        assert backend in summary.runs_on, backend
        assert backend in contributor.cli_help, backend


def test_help_scopes_the_single_node_backends() -> None:
    """docker and kubernetes_job are the single-node list; volcano_job is for multi-node only."""
    help_text = " ".join(AutomodelContributor.cli_help.split())
    assert "On a single node, that profile's backend is docker or kubernetes_job" in help_text
    assert "Multi-node training (parallelism.num_nodes above 1) runs on a volcano_job or kubernetes_job backend" in (
        help_text
    )


def test_cli_summary_fits_the_rendered_width() -> None:
    """The router prints the summary through an 80-column Rich console."""
    summary = AutomodelContributor().get_cli_summary()
    assert summary is not None
    rendered = summary.render("automodel")
    assert [line for line in rendered.splitlines() if len(line) > 80] == []


def test_backend_help_goes_deeper_than_the_top_level_summary() -> None:
    contributor = AutomodelContributor()
    summary = contributor.get_cli_summary()
    assert summary is not None
    summary_text = summary.render(contributor.name)
    help_text = contributor.cli_help

    assert len(help_text) > len(summary_text)
    # Job JSON fields and schema names belong on the backend, not in the overview.
    for detail in ("AutomodelJobInput", "global_batch_size", "num_nodes", "explain"):
        assert detail in help_text, detail
        assert detail not in summary_text, detail


def test_submit_help_explains_the_job_json() -> None:
    cli = AutomodelContributor().get_cli()
    submit = cli.registered_callback
    assert submit is not None and submit.help is not None
    assert "AutomodelJobInput" in submit.help
    assert "nemo customization automodel explain" in submit.help


def test_cli_overrides_label_the_backend(monkeypatch: pytest.MonkeyPatch) -> None:
    """The tracking message names this backend, so all three job id prefixes read correctly."""
    import typer
    from nhx.customization_common.cli import overrides

    captured: dict[str, object] = {}
    monkeypatch.setattr(
        overrides,
        "_replace_job_callback",
        lambda group, backend, *args, **kwargs: captured.update(backend=backend),
    )
    from nemo_automodel_plugin.cli.inputs import apply_automodel_job_cli_overrides

    apply_automodel_job_cli_overrides(typer.Typer())
    assert captured["backend"] == "automodel"
