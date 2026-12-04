# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Download-time verification and step metrics aggregation for Gym agent-eval jobs."""

from __future__ import annotations

import io
import json
import math
import tarfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from config import Step
from records import gym_timeseries_path, read_json, step_dir
from redact import redact

_TERMINAL = frozenset({"completed", "error", "cancelled"})


@dataclass(frozen=True)
class GymJobVerification:
    passed: bool
    trial_count: int
    completed_trials: int
    error_trials: int
    rewards: tuple[float, ...]
    mean_reward: float | None
    reason: str | None
    trials_bytes: bytes | None
    summary_bytes: bytes | None


@dataclass(frozen=True)
class GymStepStats:
    configured: int
    accepted: int
    refused: int
    ambiguous: int
    terminal: dict[str, int]
    scheduling_errors: int
    finalized: int
    passed: int
    failed_eval: int
    missing_results: int
    trial_total: int
    trial_completed: int
    trial_errors: int
    mean_reward: float | None
    submit_p50: float | None
    submit_p95: float | None
    queue_p50: float | None
    queue_p95: float | None
    active_p50: float | None
    active_p95: float | None
    total_p50: float | None
    total_p95: float | None
    throughput_jobs_per_s: float | None
    rollout_throughput_per_s: float | None
    partial: bool
    failures: tuple[str, ...]
    poll_samples: int = 0
    peak_queued: int | None = None
    peak_pending: int | None = None
    peak_active: int | None = None
    scan_p50: float | None = None
    scan_p95: float | None = None
    scan_max: float | None = None


def verify_agent_eval_archive(
    raw: bytes,
    *,
    expected_trials: int,
    require_perfect_reward: bool,
) -> GymJobVerification:
    """Inspect ``agent-eval-results`` tar.gz bytes before the job is deleted."""
    try:
        trials_bytes, summary_bytes = _extract_archive_files(raw)
    except (tarfile.TarError, EOFError, OSError) as exc:
        return GymJobVerification(
            passed=False,
            trial_count=0,
            completed_trials=0,
            error_trials=0,
            rewards=(),
            mean_reward=None,
            reason=f"invalid agent-eval-results archive: {exc}",
            trials_bytes=None,
            summary_bytes=None,
        )
    if trials_bytes is None:
        return GymJobVerification(
            passed=False,
            trial_count=0,
            completed_trials=0,
            error_trials=0,
            rewards=(),
            mean_reward=None,
            reason="trials.jsonl missing in agent-eval-results",
            trials_bytes=None,
            summary_bytes=summary_bytes,
        )

    trials: list[dict[str, object]] = []
    try:
        decoded = trials_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        return GymJobVerification(
            passed=False,
            trial_count=0,
            completed_trials=0,
            error_trials=0,
            rewards=(),
            mean_reward=None,
            reason=f"trials.jsonl is not valid UTF-8: {exc}",
            trials_bytes=trials_bytes,
            summary_bytes=summary_bytes,
        )

    for line_no, line in enumerate(decoded.splitlines(), start=1):
        if not line.strip():
            continue
        try:
            loaded = json.loads(line)
        except json.JSONDecodeError as exc:
            return GymJobVerification(
                passed=False,
                trial_count=len(trials),
                completed_trials=0,
                error_trials=0,
                rewards=(),
                mean_reward=None,
                reason=f"trials.jsonl line {line_no} invalid JSON: {exc}",
                trials_bytes=trials_bytes,
                summary_bytes=summary_bytes,
            )
        if not isinstance(loaded, dict):
            return GymJobVerification(
                passed=False,
                trial_count=len(trials),
                completed_trials=0,
                error_trials=0,
                rewards=(),
                mean_reward=None,
                reason=f"trials.jsonl line {line_no} is not a JSON object",
                trials_bytes=trials_bytes,
                summary_bytes=summary_bytes,
            )
        trials.append(loaded)

    completed_trials = 0
    error_trials = 0
    rewards: list[float] = []
    invalid_rewards = 0
    for trial in trials:
        status = trial.get("status")
        has_error = trial.get("error") is not None
        if status == "completed" and not has_error:
            completed_trials += 1
        if has_error or status in {"error", "failed", "cancelled"}:
            error_trials += 1
        reward = _trial_reward(trial)
        if reward is None:
            invalid_rewards += 1
        else:
            rewards.append(reward)

    mean_reward = (sum(rewards) / len(rewards)) if rewards else None
    reasons: list[str] = []
    if len(trials) != expected_trials:
        reasons.append(f"expected {expected_trials} trial(s), got {len(trials)}")
    if completed_trials != expected_trials:
        reasons.append(f"expected {expected_trials} completed trial(s), got {completed_trials}")
    if error_trials > 0:
        reasons.append(f"{error_trials} trial(s) reported error")
    if invalid_rewards > 0:
        reasons.append(f"{invalid_rewards} trial(s) missing numeric reward")
    if (
        require_perfect_reward
        and len(rewards) == expected_trials
        and not all(math.isclose(r, 1.0, rel_tol=0.0, abs_tol=1e-6) for r in rewards)
    ):
        reasons.append(f"mock rewards did not all equal 1.0: {rewards!r}")

    return GymJobVerification(
        passed=not reasons,
        trial_count=len(trials),
        completed_trials=completed_trials,
        error_trials=error_trials,
        rewards=tuple(rewards),
        mean_reward=mean_reward,
        reason="; ".join(reasons) if reasons else None,
        trials_bytes=trials_bytes,
        summary_bytes=summary_bytes,
    )


def _extract_archive_files(raw: bytes) -> tuple[bytes | None, bytes | None]:
    trials_bytes: bytes | None = None
    summary_bytes: bytes | None = None
    with tarfile.open(fileobj=io.BytesIO(raw), mode="r:gz") as archive:
        for member in archive.getmembers():
            if not member.isfile():
                continue
            name = PurePosixPath(member.name).name
            if name == "trials.jsonl" and trials_bytes is None:
                handle = archive.extractfile(member)
                if handle is not None:
                    trials_bytes = handle.read()
            elif name == "summary.json" and summary_bytes is None:
                handle = archive.extractfile(member)
                if handle is not None:
                    summary_bytes = handle.read()
    return trials_bytes, summary_bytes


def _trial_reward(trial: dict[str, object]) -> float | None:
    metadata = trial.get("metadata")
    if not isinstance(metadata, dict):
        return None
    raw_reward = metadata.get("reward")
    if isinstance(raw_reward, bool) or not isinstance(raw_reward, (int, float)):
        return None
    value = float(raw_reward)
    if not math.isfinite(value):
        return None
    return value


def aggregate_gym_metrics(run_dir: Path, step: Step) -> GymStepStats:
    """Aggregate job records for one Gym step into counts, reward stats, and latency quantiles."""
    configured = step.count * step.workspaces
    directory = step_dir(run_dir, step.id)
    if not directory.is_dir():
        return GymStepStats(
            configured=configured,
            accepted=0,
            refused=0,
            ambiguous=0,
            terminal={},
            scheduling_errors=0,
            finalized=0,
            passed=0,
            failed_eval=0,
            missing_results=0,
            trial_total=0,
            trial_completed=0,
            trial_errors=0,
            mean_reward=None,
            submit_p50=None,
            submit_p95=None,
            queue_p50=None,
            queue_p95=None,
            active_p50=None,
            active_p95=None,
            total_p50=None,
            total_p95=None,
            throughput_jobs_per_s=None,
            rollout_throughput_per_s=None,
            partial=False,
            failures=(),
        )

    accepted = 0
    refused = 0
    ambiguous = 0
    terminal: dict[str, int] = {}
    scheduling_errors = 0
    finalized = 0
    passed = 0
    failed_eval = 0
    missing_results = 0
    trial_total = 0
    trial_completed = 0
    trial_errors = 0
    reward_sum = 0.0
    reward_weight = 0

    submit_latencies: list[float] = []
    queue_waits: list[float] = []
    active_durations: list[float] = []
    total_durations: list[float] = []
    window_starts: list[float] = []
    window_ends: list[float] = []
    timing_clocks: set[str | None] = set()
    comparable = True
    completed_jobs = 0
    partial = False
    failures: list[str] = []

    for path in sorted(directory.glob("*.record.json")):
        payload = read_json(path)
        name = payload.get("job_name")
        if not isinstance(name, str):
            continue
        submit_state = payload.get("submit")
        if submit_state == "refused" or submit_state == "rejected":
            refused += 1
            scheduling_errors += 1
            partial = True
            failures.append(_failure_line(name, payload, "submit refused"))
            continue
        if submit_state in {"ambiguous", "submitting"}:
            ambiguous += 1
            scheduling_errors += 1
            partial = True
            failures.append(_failure_line(name, payload, f"submit {submit_state}"))
            continue
        if submit_state != "accepted":
            continue

        accepted += 1
        history = payload.get("status_history")
        statuses = [item for item in history if isinstance(item, str)] if isinstance(history, list) else []
        last = statuses[-1] if statuses else "unknown"
        terminal[last] = terminal.get(last, 0) + 1
        if last == "error" and "active" not in statuses:
            scheduling_errors += 1
        if last == "completed":
            completed_jobs += 1

        if payload.get("finalized") is True:
            finalized += 1
        else:
            partial = True

        if payload.get("result_registered") is not True:
            missing_results += 1
            partial = True

        if payload.get("passed") is True:
            passed += 1
        else:
            partial = True
            if last == "completed":
                failed_eval += 1
            failures.append(_failure_line(name, payload, f"status={last}"))

        t_total = _int(payload.get("trial_count"))
        t_done = _int(payload.get("completed_trials"))
        t_err = _int(payload.get("error_trials"))
        trial_total += t_total
        trial_completed += t_done
        trial_errors += t_err
        job_mean = _num(payload.get("mean_reward"))
        if job_mean is not None and t_total > 0:
            reward_sum += job_mean * t_total
            reward_weight += t_total

        sub_start = _num(payload.get("submit_started_at"))
        sub_end = _num(payload.get("submitted_at"))
        active_at = _num(payload.get("active_at"))
        term_at = _num(payload.get("terminal_seen_at"))
        if sub_start is not None and sub_end is not None and sub_end >= sub_start:
            submit_latencies.append(sub_end - sub_start)

        sub_clock = payload.get("clock_id")
        term_clock = payload.get("terminal_clock_id")
        if last in _TERMINAL and sub_end is not None and term_at is not None and sub_clock == term_clock:
            timing_clocks.add(sub_clock if isinstance(sub_clock, str) else None)
            if sub_start is not None:
                window_starts.append(sub_start)
            window_ends.append(term_at)
            if term_at >= sub_end:
                total_durations.append(term_at - sub_end)
            if active_at is not None and active_at >= sub_end:
                queue_waits.append(active_at - sub_end)
                if term_at >= active_at:
                    active_durations.append(term_at - active_at)
            elif term_at >= sub_end:
                queue_waits.append(term_at - sub_end)
        elif last in _TERMINAL:
            comparable = False

    if accepted < configured:
        partial = True

    mean_reward = (reward_sum / reward_weight) if reward_weight > 0 else None
    throughput_jobs_per_s: float | None = None
    rollout_throughput_per_s: float | None = None
    if comparable and len(timing_clocks) == 1 and window_starts and window_ends:
        elapsed = max(window_ends) - min(window_starts)
        if elapsed > 0:
            throughput_jobs_per_s = completed_jobs / elapsed
            rollout_throughput_per_s = trial_completed / elapsed

    ts_summary = _read_timeseries_summary(gym_timeseries_path(run_dir, step.id))

    return GymStepStats(
        configured=configured,
        accepted=accepted,
        refused=refused,
        ambiguous=ambiguous,
        terminal=terminal,
        scheduling_errors=scheduling_errors,
        finalized=finalized,
        passed=passed,
        failed_eval=failed_eval,
        missing_results=missing_results,
        trial_total=trial_total,
        trial_completed=trial_completed,
        trial_errors=trial_errors,
        mean_reward=mean_reward,
        submit_p50=_percentile(submit_latencies, 0.50),
        submit_p95=_percentile(submit_latencies, 0.95),
        queue_p50=_percentile(queue_waits, 0.50),
        queue_p95=_percentile(queue_waits, 0.95),
        active_p50=_percentile(active_durations, 0.50),
        active_p95=_percentile(active_durations, 0.95),
        total_p50=_percentile(total_durations, 0.50),
        total_p95=_percentile(total_durations, 0.95),
        throughput_jobs_per_s=throughput_jobs_per_s,
        rollout_throughput_per_s=rollout_throughput_per_s,
        partial=partial,
        failures=tuple(failures),
        poll_samples=ts_summary[0],
        peak_queued=ts_summary[1],
        peak_pending=ts_summary[2],
        peak_active=ts_summary[3],
        scan_p50=ts_summary[4],
        scan_p95=ts_summary[5],
        scan_max=ts_summary[6],
    )


def _read_timeseries_summary(
    path: Path,
) -> tuple[int, int | None, int | None, int | None, float | None, float | None, float | None]:
    if not path.is_file():
        return 0, None, None, None, None, None, None
    samples = 0
    queued_vals: list[int] = []
    pending_vals: list[int] = []
    active_vals: list[int] = []
    scan_durations: list[float] = []
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(entry, dict):
            continue
        samples += 1
        scan = _num(entry.get("scan_duration_s"))
        if scan is not None:
            scan_durations.append(scan)
        counts = entry.get("counts")
        if isinstance(counts, dict):
            queued_vals.append(_int(counts.get("queued")))
            pending_vals.append(_int(counts.get("pending")))
            active_vals.append(_int(counts.get("active")))
    if samples == 0:
        return 0, None, None, None, None, None, None
    return (
        samples,
        max(queued_vals) if queued_vals else None,
        max(pending_vals) if pending_vals else None,
        max(active_vals) if active_vals else None,
        _percentile(scan_durations, 0.50),
        _percentile(scan_durations, 0.95),
        max(scan_durations) if scan_durations else None,
    )


def _failure_line(name: str, payload: dict[str, object], fallback: str) -> str:
    reason = payload.get("verification_error")
    errors = payload.get("platform_errors")
    parts: list[str] = []
    if isinstance(reason, str) and reason:
        parts.append(reason)
    if isinstance(errors, list) and errors:
        parts.extend(str(item) for item in errors if item)
    if not parts and isinstance(payload.get("submit_error"), str):
        parts.append(str(payload["submit_error"]))
    detail = "; ".join(dict.fromkeys(parts)) or fallback
    tail = payload.get("log_tail")
    if isinstance(tail, list) and tail:
        last_line = str(tail[-1]).strip()
        if last_line:
            detail = f"{detail} (tail: {last_line})"
    return redact(f"- `{name}`: {detail}")


def _num(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    out = float(value)
    return out if math.isfinite(out) else None


def _int(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        return 0
    return value


def _percentile(values: list[float], q: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    pos = q * (len(ordered) - 1)
    lo = math.floor(pos)
    hi = math.ceil(pos)
    if lo == hi:
        return ordered[lo]
    frac = pos - lo
    return ordered[lo] + (ordered[hi] - ordered[lo]) * frac
