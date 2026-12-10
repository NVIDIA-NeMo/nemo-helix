# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Stress-test controller. Run from the repository root with ``uv run``."""

from __future__ import annotations

import logging
import subprocess
import sys
import time
from dataclasses import replace
from pathlib import Path
from typing import NoReturn, Protocol

import typer
from bundle import build_zip, digest
from cluster import ClusterWriteError
from config import (
    ConfigError,
    Step,
    Sweep,
    check_job_names,
    format_catalog,
    load_sweep,
    override_run_key,
    select_step,
    sweep_files,
)
from controller import (
    TERMINAL,
    clean_jobs,
    clean_results,
    execute_steps,
    run_job_prefix,
    selected_steps,
    step_summary,
)
from gym_runner import clean_gym_jobs
from gym_workload import MockModeError, validate_gym_steps
from helix import ContextError, HelixCluster, open_cluster
from job_profile import ProfileError, ProfileFacts, runnable_steps, validate_profile
from names import NameError, is_run_workspace, resource_name, union_workspace_names
from nemo_helix_plugin.client.errors import NemoClientError
from records import attempt_workspaces, marker_matches, read_json, write_json
from redact import redact
from report import ReportError, report_files, write_report


class _ReportStore(Protocol):
    def write_file(self, path: str, data: bytes) -> None:
        """Copy one object into the run fileset."""


_DEBUG = "Log each HTTP request and each job status change."
_HTTP_LOGGERS = ("httpx", "httpcore", "urllib3")
_LOG = logging.getLogger("stress")
_STDERR = logging.StreamHandler(sys.stderr)
_STDERR.setFormatter(logging.Formatter("%(message)s"))


def configure_logging(debug: bool) -> None:
    """Show job start, stop, error, and the report path. ``--debug`` adds HTTP and status lines."""
    if _STDERR not in _LOG.handlers:
        _LOG.addHandler(_STDERR)
    _LOG.setLevel(logging.DEBUG if debug else logging.INFO)
    for name in _HTTP_LOGGERS:
        logger = logging.getLogger(name)
        logger.setLevel(logging.DEBUG if debug else logging.WARNING)
        if debug and _STDERR not in logger.handlers:
            logger.addHandler(_STDERR)
        if not debug and _STDERR in logger.handlers:
            logger.removeHandler(_STDERR)


app = typer.Typer(
    add_completion=False,
    no_args_is_help=True,
    context_settings={"help_option_names": ["-h", "--help"]},
)
TOOL = Path(__file__).resolve().parent
DEFAULT_CONFIG = TOOL / "sweep.yaml"


def _sweep(config: Path, run_key: str | None, step: str | None) -> Sweep:
    if not config.is_file():
        raise ConfigError(f"sweep file {config} was not found")
    sweep = override_run_key(load_sweep(config), run_key)
    select_step(sweep, step)
    return sweep


def _fail(exc: Exception) -> NoReturn:
    print(redact(str(exc)), file=sys.stderr)
    raise typer.Exit(1) from exc


def _version() -> str:
    try:
        completed = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=TOOL,
            check=True,
            capture_output=True,
            text=True,
        )
    except (OSError, subprocess.CalledProcessError):
        return "unknown"
    return completed.stdout.strip() or "unknown"


def _dirs(run_key: str) -> tuple[Path, Path]:
    return TOOL / "runs" / run_key, TOOL / "output" / run_key


@app.command()
def publish(
    context: str | None = typer.Option(None, "--context", help="Saved CLI context."),
    config: Path = typer.Option(DEFAULT_CONFIG, "--config"),
    run_key: str | None = typer.Option(None, "--run-key"),
    job_profile: str = typer.Option(
        "default", "--job-profile", help="Profile name or provider/profile, such as cpu/gpu."
    ),
    debug: bool = typer.Option(False, "--debug", help=_DEBUG),
) -> None:
    """Upload the worker zip to the run fileset."""
    configure_logging(debug)
    try:
        sweep = _sweep(config, run_key, None)
        _publish(sweep, context, job_profile, force=True)
    except (ConfigError, NameError, ProfileError, ContextError, ClusterWriteError, OSError) as exc:
        _fail(exc)


@app.command("list")
def list_sweeps(
    config: Path | None = typer.Option(None, "--config", help="List one sweep file. Omit this to list every sweep."),
) -> None:
    """List sweep files and their steps. This does not contact a cluster."""
    try:
        paths = [config] if config is not None else sweep_files(TOOL)
        if not paths:
            raise ConfigError(f"no sweep files in {TOOL}")
        blocks: list[str] = []
        for path in paths:
            if not path.is_file():
                raise ConfigError(f"sweep file {path} was not found")
            label = path.name if path.parent.resolve() == TOOL else str(path)
            blocks.append(format_catalog(label, load_sweep(path)))
        print("\n\n".join(blocks))
    except (ConfigError, NameError, OSError) as exc:
        _fail(exc)


@app.command(no_args_is_help=True)
def run(
    context: str = typer.Option(..., "--context", help="Saved CLI context. Required."),
    config: Path = typer.Option(DEFAULT_CONFIG, "--config"),
    run_key: str | None = typer.Option(None, "--run-key"),
    step: str | None = typer.Option(None, "--step", help="Replace one step id from the sweep."),
    job_profile: str = typer.Option(
        "default", "--job-profile", help="Profile name or provider/profile, such as cpu/gpu."
    ),
    debug: bool = typer.Option(False, "--debug", help=_DEBUG),
    image: str | None = typer.Option(None, "--image", help="Override the sweep image for this run."),
    force: bool = typer.Option(False, "--force", help="Rerun finished steps. --step still limits the run to one step."),
    workspaces: int | None = typer.Option(
        None,
        "--workspaces",
        help="Override every step's workspace count for this run. Omit this to use the sweep.",
    ),
    internal_base_url: str | None = typer.Option(
        None,
        "--internal-base-url",
        help="Platform base URL reachable from inside Gym jobs when --context uses a loopback address.",
    ),
    allow_paid_scale: bool = typer.Option(
        False,
        "--allow-paid-scale",
        help="Confirm submitting more than 10 Gym jobs against non-mock gateway_model targets.",
    ),
) -> None:
    """Run unfinished steps, or replace the step named by ``--step``."""
    configure_logging(debug)
    try:
        context_name = _required_context(context)
        sweep = _sweep(config, run_key, step)
        explicit_image = _optional_image(image)
        image_name = explicit_image or sweep.image
        if workspaces is not None:
            sweep = _override_workspaces(sweep, _workspace_count(workspaces))
        candidates = (sweep.step(step),) if step is not None else sweep.steps
        only_gym = all(item.kind == "gym" for item in candidates)
        if only_gym and explicit_image is not None:
            raise ProfileError(
                "--image is not supported for Gym steps; agent-evaluate selects the Gym task image on the server"
            )
        for candidate in candidates:
            check_job_names(sweep.run_key, candidate)
    except (ConfigError, NameError, ContextError, ProfileError) as exc:
        _fail(exc)
    run_dir, _output = _dirs(sweep.run_key)
    try:
        primary_name = resource_name(sweep.run_key)
        cluster, facts, base_url, auth_enabled = (
            _open_workspace(context_name, job_profile, primary_name, sweep.run_key, False)
            if only_gym
            else _open_workspace(context_name, job_profile, primary_name, sweep.run_key)
        )
        _verify_bundle_context(run_dir, base_url)
        effective_image = None if only_gym else (image_name or facts.task_image)
        if not only_gym and effective_image is None:
            raise ProfileError(
                "the sweep has no image and the profile has no default task image; set image in the sweep or pass --image"
            )
        payload = build_zip(TOOL / "worker") if any(item.kind in {"hammer", "barrier"} for item in candidates) else b""
        worker_digest = digest(payload) if payload else ""
        chosen = selected_steps(
            sweep, run_dir, step, force=force, image=effective_image, worker_digest=worker_digest, profile=facts
        )
        if not chosen:
            print(f"every step in {sweep.run_key} is already complete; use --force or --step to rerun", file=sys.stderr)
            if run_dir.is_dir():
                _finish_or_fail(sweep, run_dir, _output, ran=[], skipped=[], only=None, cluster=None)
            return
        kept, skipped = runnable_steps(chosen, auth_enabled=auth_enabled, only=step)
        kept_steps = [item for item, _force in kept]
        validate_profile(facts, kept_steps, require_stock_image=not only_gym)
        resolved_internal_url = validate_gym_steps(
            sweep,
            kept_steps,
            allow_paid_scale=allow_paid_scale,
            base_url=base_url,
            backend=facts.backend,
            internal_base_url=internal_base_url,
        )
        spaces = union_workspace_names(sweep.run_key, [item.workspaces for item, _force in kept])
        previous = [space for item, _ in kept for space in attempt_workspaces(run_dir, sweep.run_key, item)]
        opened: dict[str, HelixCluster] = {primary_name: cluster}
        for space in dict.fromkeys([*spaces, *previous]):
            if space not in opened:
                shard, _facts, _url, _auth = (
                    _open_workspace(context_name, job_profile, space, sweep.run_key, False)
                    if only_gym
                    else _open_workspace(context_name, job_profile, space, sweep.run_key)
                )
                opened[space] = shard
        for space, target in opened.items():
            if not target.verify_run_fileset(claim=space == primary_name or space in spaces):
                raise ContextError(f"fileset {space}/{space} has no verified owner for recovery")
        _announce(facts, auth_enabled, effective_image, spaces or None)
        if skipped:
            print(f"auth is disabled; skipping {', '.join(skipped)}", file=sys.stderr)
        needs_worker = any(item.kind in {"hammer", "barrier"} for item, _force in kept)
        _write_meta(
            run_dir,
            sweep,
            context_name,
            base_url,
            facts,
            auth_enabled,
            worker_digest if needs_worker else "",
            effective_image,
            list(opened),
        )
    except (ConfigError, NameError, ProfileError, ContextError, ClusterWriteError, NemoClientError, OSError) as exc:
        _fail(exc)
    try:
        if needs_worker:
            for space in spaces:
                opened[space].sync_worker(payload)
        code = 0
        if kept:
            code = execute_steps(
                sweep,
                run_dir,
                kept,
                cluster,
                profile_name=facts.name,
                provider=facts.provider,
                fileset=primary_name,
                ttl_before=facts.ttl_seconds_before_active,
                ttl_active=facts.ttl_seconds_active,
                clock=time.monotonic,
                sleep=time.sleep,
                image=effective_image,
                worker_digest=worker_digest,
                profile=facts,
                workspace_clusters=opened,
                internal_base_url=resolved_internal_url,
            )
    except (ConfigError, ContextError, ClusterWriteError, MockModeError, NemoClientError, OSError) as exc:
        print(redact(str(exc)), file=sys.stderr)
        code = 1
    _finish_or_fail(
        sweep,
        run_dir,
        _output,
        ran=[item.id for item, _force in kept],
        skipped=skipped,
        only=step,
        cluster=cluster,
    )
    if code != 0:
        raise typer.Exit(code)


@app.command()
def report(
    context: str | None = typer.Option(None, "--context", help="Saved CLI context."),
    config: Path = typer.Option(DEFAULT_CONFIG, "--config"),
    run_key: str | None = typer.Option(None, "--run-key"),
    job_profile: str = typer.Option(
        "default", "--job-profile", help="Profile name or provider/profile, such as cpu/gpu."
    ),
    debug: bool = typer.Option(False, "--debug", help=_DEBUG),
) -> None:
    """Build the local report, then copy it to the run fileset."""
    configure_logging(debug)
    try:
        sweep = _sweep(config, run_key, None)
        run_dir, output_dir = _dirs(sweep.run_key)
        write_report(sweep, run_dir, output_dir)
        _report_written(output_dir / "report.md")
    except (ConfigError, NameError, ReportError, OSError) as exc:
        _fail(exc)
    try:
        cluster, _facts, _base_url, _auth, _digest = _publish(sweep, context, job_profile, force=False)
        _copy_report(output_dir, cluster)
        print(f"report copied to the {resource_name(sweep.run_key)} fileset", file=sys.stderr)
    except (ProfileError, ContextError, ClusterWriteError, OSError) as exc:
        print(exc, file=sys.stderr)
        raise typer.Exit(1) from exc


@app.command("clean-results")
def clean_results_command(
    context: str | None = typer.Option(None, "--context", help="Saved CLI context."),
    config: Path = typer.Option(DEFAULT_CONFIG, "--config"),
    run_key: str | None = typer.Option(None, "--run-key"),
    job_profile: str = typer.Option(
        "default", "--job-profile", help="Profile name or provider/profile, such as cpu/gpu."
    ),
    debug: bool = typer.Option(False, "--debug", help=_DEBUG),
) -> None:
    """Delete this run's fileset objects, local bundle, and report directory."""
    configure_logging(debug)
    try:
        sweep = _sweep(config, run_key, None)
        run_dir, output_dir = _dirs(sweep.run_key)
        saved_kinds = _recorded_job_kinds(run_dir)
        has_gym = any(item.kind == "gym" for item in sweep.steps) or "gym" in saved_kinds
        has_standard = any(item.kind != "gym" for item in sweep.steps) or bool(saved_kinds - {"gym"})
        only_gym = has_gym and not has_standard
        spaces = _cleanup_workspaces(sweep, run_dir)
        clusters: list[HelixCluster] = []
        for space in spaces:
            cluster, _facts, base_url, _auth = (
                _open_workspace(context, job_profile, space, sweep.run_key, False)
                if only_gym
                else _open_workspace(context, job_profile, space, sweep.run_key)
            )
            _verify_bundle_context(run_dir, base_url)
            if cluster.verify_run_fileset():
                prefix = run_job_prefix(sweep.run_key)
                active = any(job.status not in TERMINAL for job in cluster.jobs(prefix))
                if has_gym and not active:
                    active = any(job.status not in TERMINAL for job in cluster.gym_jobs(prefix))
                if active:
                    raise ContextError(f"run {sweep.run_key} still has active jobs in {space}. Use clean-jobs first")
                clusters.append(cluster)
        clean_results(clusters, run_dir, output_dir)
    except (ConfigError, NameError, ProfileError, ContextError, ClusterWriteError, OSError) as exc:
        _fail(exc)


def _cleanup_workspaces(sweep: Sweep, run_dir: Path) -> list[str]:
    counts = [step.workspaces for step in sweep.steps]
    recorded = _recorded_workspaces(run_dir, sweep.run_key)
    previous = [space for step in sweep.steps for space in attempt_workspaces(run_dir, sweep.run_key, step)]
    return list(
        dict.fromkeys(
            [resource_name(sweep.run_key), *recorded, *previous, *union_workspace_names(sweep.run_key, counts)]
        )
    )


def _bundle_url(run_dir: Path) -> str | None:
    path = run_dir / "meta.json"
    url = read_json(path).get("base_url") if path.is_file() else None
    return url if isinstance(url, str) and url else None


def _verify_bundle_context(run_dir: Path, base_url: str) -> None:
    previous = _bundle_url(run_dir)
    if previous and previous != base_url:
        raise ContextError(f"local bundle {run_dir} belongs to {previous}. Use that cluster or a different run key")


def _recorded_job_kinds(run_dir: Path) -> set[str]:
    steps_dir = run_dir / "steps"
    if not steps_dir.is_dir():
        return set()
    kinds: set[str] = set()
    for path in steps_dir.glob("*/measurement.json"):
        kind = read_json(path).get("kind")
        if isinstance(kind, str) and kind:
            kinds.add(kind)
    return kinds


def _recorded_workspaces(run_dir: Path, run_key: str) -> list[str]:
    path = run_dir / "meta.json"
    stored = read_json(path).get("workspaces") if path.is_file() else None
    names = list(stored) if isinstance(stored, list) else []
    if not names:
        names = [read_json(record).get("workspace") for record in (run_dir / "steps").glob("*/*.record.json")]
    return list(dict.fromkeys(name for name in names if isinstance(name, str) and is_run_workspace(run_key, name)))


@app.command("clean-jobs")
def clean_jobs_command(
    context: str | None = typer.Option(None, "--context", help="Saved CLI context."),
    config: Path = typer.Option(DEFAULT_CONFIG, "--config"),
    run_key: str | None = typer.Option(None, "--run-key"),
    job_profile: str = typer.Option(
        "default", "--job-profile", help="Profile name or provider/profile, such as cpu/gpu."
    ),
    debug: bool = typer.Option(False, "--debug", help=_DEBUG),
    workspaces: int | None = typer.Option(
        None, "--workspaces", help="Also clean this many workspaces. Omit this to clean every workspace the sweep uses."
    ),
) -> None:
    """Cancel and delete every job for this run key. This is a reset, not a measurement."""
    configure_logging(debug)
    try:
        sweep = _sweep(config, run_key, None)
        run_dir, _ = _dirs(sweep.run_key)
        saved_kinds = _recorded_job_kinds(run_dir)
        has_gym = any(item.kind == "gym" for item in sweep.steps) or "gym" in saved_kinds
        has_standard = any(item.kind != "gym" for item in sweep.steps) or bool(saved_kinds - {"gym"})
        only_gym = has_gym and not has_standard
        counts = [item.workspaces for item in sweep.steps]
        if workspaces is not None:
            counts.append(_workspace_count(workspaces))
        finished = True
        spaces = list(
            dict.fromkeys([*_cleanup_workspaces(sweep, run_dir), *union_workspace_names(sweep.run_key, counts)])
        )
        cleanup_concurrency = max((s.cleanup_concurrency or 16 for s in sweep.steps if s.kind == "gym"), default=16)
        for space in spaces:
            cluster, facts, base_url, _auth = (
                _open_workspace(context, job_profile, space, sweep.run_key, False)
                if only_gym
                else _open_workspace(context, job_profile, space, sweep.run_key)
            )
            _verify_bundle_context(run_dir, base_url)
            _announce(facts, _auth, spaces=[space])
            budget = float(facts.ttl_seconds_before_active + facts.ttl_seconds_active)
            prefix = run_job_prefix(sweep.run_key)
            if has_standard:
                finished = (
                    clean_jobs(
                        cluster,
                        prefix,
                        clock=time.monotonic,
                        sleep=time.sleep,
                        budget=budget,
                    )
                    and finished
                )
            if has_gym:
                finished = (
                    clean_gym_jobs(
                        cluster,
                        prefix,
                        concurrency=cleanup_concurrency,
                        clock=time.monotonic,
                        sleep=time.sleep,
                        budget=budget,
                    )
                    and finished
                )
    except (ConfigError, NameError, ProfileError, ContextError, OSError) as exc:
        _fail(exc)
    if not finished:
        raise typer.Exit(1)


def _open(sweep: Sweep, context: str | None, job_profile: str) -> tuple[HelixCluster, ProfileFacts, str, bool]:
    only_gym = all(item.kind == "gym" for item in sweep.steps)
    if only_gym:
        return _open_workspace(context, job_profile, resource_name(sweep.run_key), sweep.run_key, False)
    return _open_workspace(context, job_profile, resource_name(sweep.run_key), sweep.run_key)


def _open_workspace(
    context: str | None,
    job_profile: str,
    workspace: str,
    run_key: str,
    require_stock_image: bool = True,
) -> tuple[HelixCluster, ProfileFacts, str, bool]:
    return open_cluster(
        context=context,
        workspace=workspace,
        profile_name=job_profile,
        run_key=run_key,
        require_stock_image=require_stock_image,
    )


def _override_workspaces(sweep: Sweep, count: int) -> Sweep:
    return replace(sweep, steps=tuple(replace(step, workspaces=count) for step in sweep.steps))


def _workspace_count(value: int) -> int:
    if value < 1:
        raise NameError("--workspaces must be a positive integer")
    return value


def _publish(
    sweep: Sweep,
    context: str | None,
    job_profile: str,
    *,
    force: bool,
) -> tuple[HelixCluster, ProfileFacts, str, bool, str]:
    cluster, facts, base_url, auth_enabled = _open(sweep, context, job_profile)
    run_dir, _ = _dirs(sweep.run_key)
    _verify_bundle_context(run_dir, base_url)
    cluster.verify_run_fileset(claim=True)
    _announce(facts, auth_enabled)
    payload = build_zip(TOOL / "worker")
    worker_digest = cluster.sync_worker(payload) if force else ""
    return cluster, facts, base_url, auth_enabled, worker_digest


def _required_context(context: str) -> str:
    name = context.strip()
    if not name:
        raise ContextError("--context is required")
    return name


def _finish_or_fail(
    sweep: Sweep,
    run_dir: Path,
    output_dir: Path,
    *,
    ran: list[str],
    skipped: list[str],
    only: str | None,
    cluster: _ReportStore | None,
) -> None:
    try:
        _finish(sweep, run_dir, output_dir, ran=ran, skipped=skipped, only=only, cluster=cluster)
    except (ReportError, ClusterWriteError, NemoClientError, OSError) as exc:
        _fail(exc)


def _finish(
    sweep: Sweep,
    run_dir: Path,
    output_dir: Path,
    *,
    ran: list[str],
    skipped: list[str],
    only: str | None,
    cluster: _ReportStore | None,
) -> None:
    """Write the report, say where it is, and copy it when a cluster is open."""
    ran_ids = set(ran)
    skipped_ids = set(skipped)
    for step in sweep.steps:
        _LOG.debug("  %s: %s", step.id, _outcome(run_dir, step, ran_ids, skipped_ids, only))
    _LOG.debug("records: %s", run_dir)
    write_report(sweep, run_dir, output_dir)
    report_path = output_dir / "report.md"
    _report_written(report_path)
    if cluster is not None:
        fileset = resource_name(sweep.run_key)
        _copy_report(output_dir, cluster)
        print(f"report copied to the {fileset} fileset", file=sys.stderr)


def _outcome(run_dir: Path, step: Step, ran: set[str], skipped: set[str], only: str | None) -> str:
    if step.id in skipped:
        return "skipped because auth is disabled"
    if step.id in ran:
        return step_summary(run_dir, step.id)
    if only is not None:
        return "not selected"
    if marker_matches(run_dir, step):
        return "already complete"
    return "not run"


def _report_written(path: Path) -> None:
    print(f"report: {path}", file=sys.stderr)


def _copy_report(output_dir: Path, cluster: _ReportStore) -> None:
    for path in report_files(output_dir):
        cluster.write_file(f"reports/{path.name}", path.read_bytes())


def _optional_image(image: str | None) -> str | None:
    if image is None:
        return None
    name = image.strip()
    if not name:
        raise ProfileError("--image is empty")
    return name


def _announce(
    facts: ProfileFacts, auth_enabled: bool, image: str | None = None, spaces: list[str] | None = None
) -> None:
    state = "enabled" if auth_enabled else "disabled"
    chosen = f"; image {image}" if image else ""
    print(f"using profile {facts.provider}/{facts.name} ({facts.backend}){chosen}; auth {state}", file=sys.stderr)
    if spaces is not None:
        label = "workspace" if len(spaces) == 1 else "workspaces"
        print(f"{label}: {', '.join(spaces)}", file=sys.stderr)


def _write_meta(
    run_dir: Path,
    sweep: Sweep,
    context: str | None,
    base_url: str,
    facts: ProfileFacts,
    auth_enabled: bool,
    worker_digest: str,
    image: str | None = None,
    workspaces: list[str] | None = None,
) -> None:
    write_json(
        run_dir / "meta.json",
        {
            "context": context or "",
            "base_url": base_url,
            "profile": facts.name,
            "backend": facts.backend,
            "auth": "enabled" if auth_enabled else "disabled",
            "ttl_seconds_before_active": facts.ttl_seconds_before_active,
            "ttl_seconds_active": facts.ttl_seconds_active,
            "image": image or "",
            "worker_digest": worker_digest,
            "workspaces": list(dict.fromkeys([*_recorded_workspaces(run_dir, sweep.run_key), *(workspaces or [])])),
            "controller_version": _version(),
            "pods": {
                kind: {
                    "cpu_request": pod.cpu_request,
                    "memory_request": pod.memory_request,
                    "cpu_limit": pod.cpu_limit,
                    "memory_limit": pod.memory_limit,
                }
                for kind, pod in sweep.pods.items()
            },
        },
    )


if __name__ == "__main__":
    app()
