# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Markdown and SVG rendering helpers for Gym agent-evaluate stress sections."""

from __future__ import annotations

from pathlib import Path

from config import Step
from gym_results import aggregate_gym_metrics

_GYM_RESULTS = (
    "Accepted",
    "Terminal",
    "Finalized",
    "Passed",
    "Scheduling",
    "Missing",
    "Trials",
    "Mean Reward",
    "Submit p50/p95",
    "Queue p50/p95",
    "Active p50/p95",
    "Total p50/p95",
    "Throughput",
    "Rollout Rate",
    "Partial",
)


def gym_inputs(step: Step) -> list[tuple[str, str]]:
    return [
        ("Count", str(step.count)),
        ("Workspaces", str(step.workspaces)),
        ("Environment", step.environment or ""),
        ("Env Mode", step.environment_mode or ""),
        ("Model Mode", step.model_mode or ""),
        ("Model", step.model_name or "auto"),
        ("Tasks/Job", _opt(step.tasks_per_job)),
        ("Repeats", _opt(step.num_repeats)),
        ("Eval Concurrency", _opt(step.eval_concurrency)),
        ("Startup (s)", _opt(step.startup_timeout_s)),
        ("Collection (s)", _opt(step.collection_timeout_s)),
        ("Submit Concurrency", _opt(step.submit_concurrency)),
        ("Cleanup Concurrency", _opt(step.cleanup_concurrency)),
    ]


def gym_result_columns() -> tuple[str, ...]:
    return _GYM_RESULTS


def gym_about() -> str:
    return (
        "Gym submits `agent-evaluate` jobs (`GymRunnerTarget`) using bounded-concurrency submission and cleanup. "
        "`Finalized` counts jobs that reached a terminal state, were deleted, and disappeared from job listings; "
        "`Passed` counts finalized jobs that ended `completed` with verified `agent-eval-results` trials and rewards "
        "(collected before deletion)."
    )


def gym_chart_caption() -> str:
    return "The bars show completed Gym job throughput, in jobs per second."


def gym_metrics_legend() -> list[str]:
    return [
        "- Accepted is how many creates the platform accepted (including ambiguous creates reconciled on the server).",
        "- Terminal counts the last status reported for each accepted job.",
        "- Finalized counts accepted jobs that reached terminal state, were deleted, and vanished from listings.",
        "- Passed counts completed jobs whose `agent-eval-results` archive contained all expected completed trials "
        "(and reward == 1.0 when `model_mode` is `igw_mock`).",
        "- Scheduling counts refused/ambiguous submits plus accepted jobs that reached error without becoming active.",
        "- Missing counts accepted jobs without a downloadable `agent-eval-results` archive before deletion.",
        "- Submit/Queue/Active/Total report `p50 / p95` seconds across comparable-clock jobs.",
        "- Throughput is completed jobs divided by the total submit-start to last-terminal window, in jobs per second.",
        "- Rollout Rate is completed trials divided by that same window, in trials per second.",
    ]


def gym_row(run_dir: Path, step: Step, varying: list[str], inputs: dict[str, str]) -> str:
    stats = aggregate_gym_metrics(run_dir, step)
    terminal_text = ", ".join(f"{key}={value}" for key, value in sorted(stats.terminal.items()))
    trials_text = f"{stats.trial_completed}/{stats.trial_total}" if stats.trial_total or stats.accepted else ""
    reward_text = f"{stats.mean_reward:.3f}" if stats.mean_reward is not None else ""
    throughput_text = f"{stats.throughput_jobs_per_s:.3f} jobs/s" if stats.throughput_jobs_per_s is not None else ""
    rollout_text = (
        f"{stats.rollout_throughput_per_s:.3f} trials/s" if stats.rollout_throughput_per_s is not None else ""
    )
    cells: list[object] = [
        step.id,
        *(inputs[label] for label in varying),
        stats.accepted,
        terminal_text,
        stats.finalized,
        stats.passed,
        stats.scheduling_errors,
        stats.missing_results,
        trials_text,
        reward_text,
        _pair(stats.submit_p50, stats.submit_p95),
        _pair(stats.queue_p50, stats.queue_p95),
        _pair(stats.active_p50, stats.active_p95),
        _pair(stats.total_p50, stats.total_p95),
        throughput_text,
        rollout_text,
        "yes" if stats.partial else "no",
    ]
    return "| " + " | ".join(str(cell) for cell in cells) + " |"


def gym_chart_row(run_dir: Path, step: Step) -> tuple[str, float]:
    stats = aggregate_gym_metrics(run_dir, step)
    return step.id, stats.throughput_jobs_per_s or 0.0


def gym_details(run_dir: Path, step: Step) -> list[str]:
    stats = aggregate_gym_metrics(run_dir, step)
    lines: list[str] = []
    if stats.poll_samples > 0:
        scan_text = (
            f"scan p50/p95/max={stats.scan_p50:.3f}s/{stats.scan_p95:.3f}s/{stats.scan_max:.3f}s"
            if stats.scan_p50 is not None and stats.scan_p95 is not None and stats.scan_max is not None
            else "scan=n/a"
        )
        lines.append(
            f"  - timeseries: samples={stats.poll_samples}, peak_queued={stats.peak_queued}, "
            f"peak_pending={stats.peak_pending}, peak_active={stats.peak_active}, {scan_text}"
        )
    if stats.failures:
        lines.extend(["", f"### {step.id} failures", "", *stats.failures])
    return lines


def _opt(value: int | None) -> str:
    return "" if value is None else str(value)


def _pair(p50: float | None, p95: float | None) -> str:
    if p50 is None and p95 is None:
        return ""
    left = f"{p50:.3f}s" if p50 is not None else "n/a"
    right = f"{p95:.3f}s" if p95 is not None else "n/a"
    return f"{left} / {right}"
