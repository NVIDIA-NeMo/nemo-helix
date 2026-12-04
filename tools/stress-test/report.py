# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Static Markdown and HTML reports. Nothing here is served or fetched."""

from __future__ import annotations

import html
import json
import math
from dataclasses import dataclass
from pathlib import Path
from statistics import mean

from config import Step, Sweep
from gym_report import (
    gym_about,
    gym_chart_caption,
    gym_chart_row,
    gym_details,
    gym_inputs,
    gym_metrics_legend,
    gym_result_columns,
    gym_row,
)
from records import cohort_path, history_path, measured_step, read_json, recorded_measurement, step_dir
from redact import redact

_GROUPS = (
    ("exit", ("exit",)),
    ("idle", ("idle",)),
    ("barrier", ("barrier",)),
    ("files", ("hammer",)),
    ("secrets", ("hammer",)),
    ("auth", ("hammer",)),
    ("gym", ("gym",)),
)
_EXIT_RESULTS = ("Accepted", "Terminal", "Scheduling", "Throughput")
_BARRIER_RESULTS = (
    "Accepted",
    "Ready",
    "Peak running",
    "Submit",
    "Ready time",
    "Release to finalized",
    "Barrier",
    "Timeout",
    "Unknown",
)
_HAMMER_RESULTS = (
    "Accepted",
    "Terminal",
    "Scheduling",
    "Missing",
    "Partial",
    "Zip fetch (s)",
    "Throughput",
)
_POD_FIELDS = (
    ("CPU request", "cpu_request"),
    ("Memory request", "memory_request"),
    ("CPU limit", "cpu_limit"),
    ("Memory limit", "memory_limit"),
)


class ReportError(ValueError):
    """The local bundle cannot produce a report."""


def write_report(sweep: Sweep, run_dir: Path, output_dir: Path) -> None:
    """Write ``report.md``, ``report.html``, and the SVG charts next to the Markdown."""
    if not run_dir.is_dir():
        raise ReportError(f"local bundle {run_dir} does not exist")
    output_dir.mkdir(parents=True, exist_ok=True)
    meta = _meta(run_dir)
    steps = [measured_step(run_dir, step) for step in sweep.steps]
    sections: list[str] = [_overview(sweep, meta)]
    charts: dict[str, str] = {}
    for group, kinds in _GROUPS:
        configured = [step for step in steps if _in_group(step, group, kinds)]
        if group == "gym" and not configured:
            continue
        ran = [step for step in configured if _has_records(run_dir, step)]
        chart_name = f"{group}.svg"
        if ran:
            charts[chart_name] = _chart(group, [_chart_row(group, run_dir, step) for step in ran])
        sections.append(_section(sweep, group, ran, configured, chart_name if ran else None, run_dir))
    markdown = redact("\n".join(sections) + "\n")
    document = _html(markdown, charts)
    (output_dir / "report.md").write_text(markdown)
    (output_dir / "report.html").write_text(document)
    for name, chart in charts.items():
        (output_dir / name).write_text(chart)
    for group, _ in _GROUPS:
        path = output_dir / f"{group}.svg"
        if path.name not in charts:
            path.unlink(missing_ok=True)


def report_files(output_dir: Path) -> list[Path]:
    names = {"report.md", "report.html", *(f"{group}.svg" for group, _ in _GROUPS)}
    return [path for name in sorted(names) if (path := output_dir / name).is_file() and not path.is_symlink()]


def _meta(run_dir: Path) -> dict[str, object]:
    path = run_dir / "meta.json"
    if not path.is_file():
        return {}
    return read_json(path)


def _overview(sweep: Sweep, meta: dict[str, object]) -> str:
    rows = [
        f"# Stress report `{sweep.run_key}`",
        "",
        f"- Context: `{_text(meta.get('context'), 'unknown')}`",
        f"- Base URL: `{_text(meta.get('base_url'), 'unknown')}`",
        f"- Profile: `{_text(meta.get('profile'), 'unknown')}`",
        f"- Backend: `{_text(meta.get('backend'), 'unknown')}`",
        f"- Latest invocation image: `{_text(meta.get('image') or None, 'profile default')}`",
        f"- Auth: `{_text(meta.get('auth'), 'unknown')}`",
        f"- TTL before active: `{_text(meta.get('ttl_seconds_before_active'), 'unknown')}`",
        f"- TTL active: `{_text(meta.get('ttl_seconds_active'), 'unknown')}`",
        f"- Latest invocation worker digest: `{_text(meta.get('worker_digest'), 'unknown')}`",
        f"- Controller: `{_text(meta.get('controller_version'), 'unknown')}`",
        "",
        "Each section below is one benchmark. Rows in a section use the same metrics. "
        "Count, where a section has it, is the number of jobs that step starts in each workspace. "
        "A run with more than one workspace submits that count to every workspace, round-robin.",
    ]
    return "\n".join(rows)


def _in_group(step: Step, group: str, kinds: tuple[str, ...]) -> bool:
    if step.kind not in kinds:
        return False
    if group in {"exit", "idle", "barrier", "gym"}:
        return True
    return step.service == group


def _has_records(run_dir: Path, step: Step) -> bool:
    directory = step_dir(run_dir, step.id)
    return directory.is_dir() and any(directory.glob("*.record.json"))


def _section(
    sweep: Sweep, group: str, steps: list[Step], configured: list[Step], chart_name: str | None, run_dir: Path
) -> str:
    lines = ["", f"## {group}", "", _about(group)]
    if not configured:
        lines.extend(["", "No steps in the loaded sweep."])
        return "\n".join(lines)
    stable, varying = _split_inputs([_inputs(group, step) for step in configured])
    pod_rows = {step.id: _pod_parameters(sweep, run_dir, step, recorded=bool(steps)) for step in steps or configured}
    shared_pods, varying_pods = _split_inputs(list(pod_rows.values()))
    parameters = [*shared_pods, *stable]
    if parameters:
        lines.extend(["", *_parameter_table(parameters)])
    if not steps:
        lines.extend(["", "No steps in this group have run."])
        return "\n".join(lines)
    if chart_name is not None:
        lines.extend(["", f"![{group}]({chart_name})", "", _chart_caption(group)])
    lines.extend(["", *_metrics(group), ""])
    varying.extend(varying_pods)
    columns = ("Step", *varying, *_result_columns(group))
    lines.append("| " + " | ".join(columns) + " |")
    lines.append("| " + " | ".join("---" for _column in columns) + " |")
    details: list[str] = []
    for step in steps:
        inputs = dict([*_inputs(group, step), *pod_rows[step.id]])
        lines.append(_row(group, run_dir, step, varying, inputs))
        details.extend(_details(group, run_dir, step))
    if group not in {"exit", "idle", "barrier", "gym"}:
        lines.extend(_operation_table(run_dir, steps))
    return "\n".join([*lines, *details])


def _pod_parameters(sweep: Sweep, run_dir: Path, step: Step, *, recorded: bool) -> list[tuple[str, str]]:
    if step.kind == "gym" and step.kind not in sweep.pods:
        return []
    if recorded:
        measured = recorded_measurement(run_dir, step.id)
        if step.kind == "gym" and not any(key in measured for _label, key in _POD_FIELDS):
            return []
        return [(label, _text(measured.get(key), "unrecorded")) for label, key in _POD_FIELDS]
    pod = sweep.pods.get(step.kind)
    if pod is None:
        return []
    values = pod.measurement()
    return [(label, values[key]) for label, key in _POD_FIELDS]


def _parameter_table(rows: list[tuple[str, str]]) -> list[str]:
    lines = [
        "These inputs are the same for every step in this section.",
        "",
        "| Parameter | Value |",
        "| --- | --- |",
    ]
    lines.extend(f"| {label} | {value} |" for label, value in rows)
    return lines


def _inputs(group: str, step: Step) -> list[tuple[str, str]]:
    if group == "gym":
        return gym_inputs(step)
    count = [("Count", str(step.count)), ("Workspaces", str(step.workspaces))]
    if group == "exit":
        return count
    if group == "idle":
        return [*count, ("Duration", _optional(step.duration_seconds))]
    if group == "barrier":
        return [
            ("Jobs per workspace", str(step.count)),
            ("Workspaces", str(step.workspaces)),
            ("Timeout (s)", _optional(step.timeout_seconds)),
        ]
    rate = "" if step.rate_per_second is None else str(step.rate_per_second)
    return [*count, ("Duration", _optional(step.duration_seconds)), ("Rate", rate)]


def _optional(value: int | None) -> str:
    return "" if value is None else str(value)


def _split_inputs(rows: list[list[tuple[str, str]]]) -> tuple[list[tuple[str, str]], list[str]]:
    if not rows:
        return [], []
    stable: list[tuple[str, str]] = []
    varying: list[str] = []
    for index, (label, _value) in enumerate(rows[0]):
        values = [row[index][1] for row in rows]
        if len(set(values)) == 1:
            stable.append((label, values[0]))
        else:
            varying.append(label)
    return stable, varying


def _result_columns(group: str) -> tuple[str, ...]:
    if group == "gym":
        return gym_result_columns()
    if group == "barrier":
        return _BARRIER_RESULTS
    if group in {"exit", "idle"}:
        return _EXIT_RESULTS
    return _HAMMER_RESULTS


def _about(group: str) -> str:
    if group == "gym":
        return gym_about()
    if group == "exit":
        return (
            "Exit runs `/bin/bash -c` with `exit 0`. The job does not download the worker. "
            "This shows how quickly the platform accepts and finishes jobs that do no work."
        )
    if group == "idle":
        return (
            "Idle runs `/bin/bash -c` with `sleep` for the step duration. The job does not download the worker. "
            "The sleep holds the pod so later jobs can pile up in the queue. "
            "Throughput is completed jobs divided by the time from the first submit until the last finish. "
            "If every job runs at once, the ceiling is the count divided by the duration."
        )
    if group == "barrier":
        return (
            "Barrier jobs download the worker zip, write a ready file, and wait. "
            "The controller releases when every job has written ready and no terminal status was sampled. "
            "Workspace polls are sequential, so this does not establish simultaneous activity. "
            "Barrier means the release file was seen and the job exited 0. "
            "Timeout means the job reached its timeout first and exited 1."
        )
    service = group
    return (
        f"The {service} hammer downloads the worker zip, then calls the {service} service at the configured rate "
        "for the step duration. "
        "Zip fetch is the time spent downloading the worker before those calls, and it is separate from service latency."
    )


def _chart_caption(group: str) -> str:
    if group == "gym":
        return gym_chart_caption()
    if group == "barrier":
        return (
            "The bars show the largest sum of sequential workspace samples while the controller waited for ready files."
        )
    if group in {"exit", "idle"}:
        return "The bars are throughput, in jobs per second."
    return "The bars are throughput, in operations per second."


def _metrics(group: str) -> list[str]:
    if group == "gym":
        return gym_metrics_legend()
    if group == "exit":
        lines = [
            "Count is the number of jobs this step starts in each workspace.",
            "Accepted is how many creates the platform accepted.",
            "Terminal counts the last status reported for each accepted job.",
            "Scheduling counts creates the platform refused, plus accepted jobs that reached error without becoming active.",
            "Throughput is completed jobs divided by the time from the first submit until the last job was seen finished, "
            "in jobs per second. The window includes submission and queueing and requires a shared clock ID.",
        ]
    elif group == "idle":
        lines = [
            "Count is the number of jobs this step starts in each workspace.",
            "Duration is how many seconds each job sleeps.",
            "Accepted is how many creates the platform accepted.",
            "Terminal counts the last status reported for each accepted job.",
            "Scheduling counts creates the platform refused, plus accepted jobs that reached error without becoming active.",
            "Throughput uses the same window as exit. A long sleep lowers the ceiling, because the jobs stay running together.",
        ]
    elif group == "barrier":
        lines = [
            "Jobs per workspace is the configured count started in each workspace.",
            "Workspaces is how many workspaces received jobs for this step.",
            "Accepted is how many creates the platform accepted.",
            "Ready is how many jobs wrote a ready file before the cohort timed out.",
            "Peak running is the largest sum of active counts sampled sequentially across workspaces during that wait.",
            "Submit is the seconds from the start of the first create until the last create returned.",
            "Ready time is the seconds from the start of submit until every job was ready, or until the timeout. "
            "It includes the submit time.",
            "Release to finalized is the seconds from the release write until every job was terminal and deleted. "
            "A recovered duration labeled `at most` uses the first confirmed absence after a pending deletion. "
            "The cell says `unavailable` when a comparable deletion time is missing.",
            "Barrier counts jobs that saw the release and exited 0.",
            "Timeout counts jobs that exited 1 because the timeout elapsed.",
            "Unknown counts accepted jobs that recorded neither reason.",
            "A step that uses more than one workspace lists the same counts again for each workspace. "
            "Fair sharing would give those workspaces similar accepted and peak counts while the jobs contend.",
        ]
    else:
        lines = [
            "Count is the number of jobs this step starts in each workspace.",
            "Duration is how many seconds each job calls the service.",
            "Rate is the target operations per second inside each job.",
            "Accepted is how many creates the platform accepted.",
            "Terminal counts the last status reported for each accepted job.",
            "Scheduling counts creates the platform refused, plus accepted jobs that reached error without becoming active.",
            "Missing counts accepted jobs whose service-stress result was not copied.",
            "Partial is yes when any job has a missing result, missing log, or unusable measurement.",
            "Zip fetch is the mean seconds the bootstrap spent downloading the worker zip.",
            "Throughput is the mean operation rate the workers reported, in operations per second.",
            "The operation table lists the mean calls per second for each operation. Each row is one step.",
        ]
    return [f"- {line}" for line in lines]


def _row(group: str, run_dir: Path, step: Step, varying: list[str], inputs: dict[str, str]) -> str:
    if group == "gym":
        return gym_row(run_dir, step, varying, inputs)
    cells: list[object] = [step.id, *(inputs[label] for label in varying)]
    if group == "barrier":
        cells.extend(_barrier_results(run_dir, step))
    else:
        stats = _stats(run_dir, step)
        cells.extend([stats["accepted"], stats["terminal"], stats["scheduling"]])
        if group not in {"exit", "idle"}:
            cells.extend(
                [
                    stats["missing"],
                    "yes" if stats["partial"] else "no",
                    stats["fetch"],
                ]
            )
        cells.append(stats["achieved"])
    return "| " + " | ".join(str(cell) for cell in cells) + " |"


def _operation_table(run_dir: Path, steps: list[Step]) -> list[str]:
    rates = [(_step_rates(run_dir, step)) for step in steps]
    columns: list[str] = []
    for row, _measured in rates:
        for name in row:
            if name not in columns:
                columns.append(name)
    if not columns:
        return []
    lines = [
        "",
        "Each cell is the mean calls of that operation per second across measured jobs. "
        "A blank cell means the step had no usable measurement window.",
        "",
        "| Step | " + " | ".join(columns) + " |",
        "| " + " | ".join("---" for _column in ("Step", *columns)) + " |",
    ]
    for step, (row, measured) in zip(steps, rates, strict=True):
        cells = [step.id, *(row.get(column, "0.000" if measured else "") for column in columns)]
        lines.append("| " + " | ".join(cells) + " |")
    return lines


def _step_rates(run_dir: Path, step: Step) -> tuple[dict[str, str], bool]:
    stats = _stats(run_dir, step)
    rates = stats["operation_rates"]
    if not isinstance(rates, dict):
        return {}, False
    return {str(key): value for key, value in rates.items() if isinstance(value, str)}, stats["measured"] is True


def _details(group: str, run_dir: Path, step: Step) -> list[str]:
    if group == "gym":
        details: list[str] = []
        measured = recorded_measurement(run_dir, step.id)
        if measured:
            provider = measured.get("profile_provider")
            profile_name = measured.get("profile_name")
            backend = measured.get("profile_backend")
            if isinstance(provider, str) and isinstance(profile_name, str) and provider and profile_name:
                backend_note = f" ({backend})" if isinstance(backend, str) and backend else ""
                details.extend(["", f"- `{step.id}` ran on profile `{provider}/{profile_name}`{backend_note}."])
        details.extend(gym_details(run_dir, step))
        return details
    details = []
    measured = recorded_measurement(run_dir, step.id)
    if measured:
        image = _text(measured.get("image"), "unrecorded")
        digest = measured.get("worker_digest")
        worker = f", worker digest `{digest}`" if isinstance(digest, str) and digest else ""
        details.extend(["", f"- `{step.id}` ran with image `{image}`{worker}."])
    if group == "barrier":
        details.extend(_workspace_lines(run_dir, step))
    failures = _failures(run_dir, step)
    if failures:
        details.extend(["", f"### {step.id} failures", "", *failures])
    return details


def _stats(run_dir: Path, step: Step) -> dict[str, object]:
    directory = step_dir(run_dir, step.id)
    accepted = 0
    terminal: dict[str, int] = {}
    scheduling = 0
    missing = 0
    partial = False
    fetches: list[float] = []
    achieved: list[float] = []
    operation_totals: dict[str, float] = {}
    usable_histories = 0
    shell = step.kind in {"exit", "idle"}
    started_at: list[float] = []
    finished_at: list[float] = []
    timing_clocks: set[str] = set()
    comparable = True
    completed = 0
    if not directory.is_dir():
        return _empty_stats()
    for path in sorted(directory.glob("*.record.json")):
        payload = read_json(path)
        name = payload.get("job_name")
        if not isinstance(name, str):
            continue
        if payload.get("submit") != "accepted":
            scheduling += 1
            continue
        accepted += 1
        history = payload.get("status_history")
        statuses = [item for item in history if isinstance(item, str)] if isinstance(history, list) else []
        last = statuses[-1] if statuses else "unknown"
        terminal[last] = terminal.get(last, 0) + 1
        if last == "error" and "active" not in statuses:
            scheduling += 1
        if shell:
            if last == "completed":
                completed += 1
            if last in {"completed", "error", "cancelled"}:
                start = _number(payload.get("submit_started_at", payload.get("submitted_at")))
                end = _number(payload.get("finished_at"))
                if end is None:
                    end = _number(payload.get("terminal_seen_at"))
                submission_clock = payload.get("clock_id")
                if (
                    start is not None
                    and end is not None
                    and isinstance(submission_clock, str)
                    and submission_clock
                    and submission_clock == payload.get("terminal_clock_id")
                ):
                    timing_clocks.add(submission_clock)
                    started_at.append(start)
                    finished_at.append(end)
                else:
                    comparable = False
            continue
        if step.kind == "barrier":
            continue
        if payload.get("download_succeeded") is not True:
            missing += 1
            partial = True
        history_file = history_path(run_dir, step.id, name)
        if not history_file.is_file():
            partial = True
            continue
        measurement = _read_history(history_file)
        partial = partial or measurement.partial
        if measurement.fetch is not None:
            fetches.append(measurement.fetch)
        elapsed = measurement.elapsed
        if elapsed is None or elapsed <= 0:
            partial = True
            continue
        if measurement.rate is not None:
            achieved.append(measurement.rate)
        usable_histories += 1
        for operation, count in measurement.counts.items():
            operation_totals[operation] = operation_totals.get(operation, 0.0) + count / elapsed
    return {
        "accepted": accepted,
        "terminal": ", ".join(f"{key}={value}" for key, value in sorted(terminal.items())),
        "scheduling": scheduling,
        "missing": missing,
        "partial": partial,
        "fetch": "" if shell else (_mean(fetches) if fetches else ""),
        "achieved": (
            _jobs_per_second(started_at, finished_at, completed) if comparable and len(timing_clocks) == 1 else ""
        )
        if shell
        else _ops_per_second(achieved),
        "measured": usable_histories > 0,
        "operation_rates": {
            operation: f"{total / usable_histories:.3f}" for operation, total in operation_totals.items()
        },
    }


def _empty_stats() -> dict[str, object]:
    return {
        "accepted": 0,
        "terminal": "",
        "scheduling": 0,
        "missing": 0,
        "partial": False,
        "fetch": "",
        "achieved": "",
        "measured": False,
        "operation_rates": {},
    }


@dataclass
class _History:
    counts: dict[str, int]
    elapsed: float | None = None
    fetch: float | None = None
    rate: float | None = None
    partial: bool = False


def _read_history(path: Path) -> _History:
    measurement = _History({})
    for line in path.read_text().splitlines():
        if not line.strip():
            continue
        try:
            payload = json.loads(line)
        except json.JSONDecodeError:
            measurement.partial = True
            continue
        if not isinstance(payload, dict):
            continue
        operation = payload.get("operation")
        if isinstance(operation, str):
            measurement.counts[operation] = measurement.counts.get(operation, 0) + 1
            continue
        if any(
            payload.get(key) is not None and _number(payload[key]) is None
            for key in ("code_fetch_seconds", "achieved_rate", "started_at", "ended_at", "measurement_seconds")
        ):
            measurement.partial = True
        if "code_fetch_seconds" in payload:
            measurement.fetch = _number(payload["code_fetch_seconds"])
        if "achieved_rate" in payload:
            measurement.rate = _number(payload["achieved_rate"])
        start = _number(payload.get("started_at"))
        end = _number(payload.get("ended_at"))
        if "measurement_seconds" in payload:
            measurement.elapsed = _number(payload["measurement_seconds"])
        elif start is not None and end is not None and end > start:
            measurement.elapsed = _number(end - start)
    return measurement


def _barrier_results(run_dir: Path, step: Step) -> list[object]:
    reasons = _exit_reasons(run_dir, step)
    cohort = _cohort(run_dir, step)
    released = cohort.get("released")
    finalized = "not released"
    if released is True:
        duration = _number(cohort.get("release_to_finalized_seconds"))
        if duration is None:
            finalized = "unavailable"
        else:
            prefix = "at most " if cohort.get("finalized_time_inferred") is True else ""
            finalized = f"{prefix}{duration:.3f}s"
    if "submit_seconds" not in cohort:
        finalized = ""
    return [
        sum(reasons.values()),
        cohort.get("ready_count", ""),
        cohort.get("peak_active", ""),
        _seconds(cohort.get("submit_seconds")) if "submit_seconds" in cohort else "",
        _seconds(cohort.get("ready_seconds")) if "ready_seconds" in cohort else "",
        finalized,
        reasons["barrier"],
        reasons["timeout"],
        reasons["unknown"],
    ]


def _workspace_lines(run_dir: Path, step: Step) -> list[str]:
    cohort = _cohort(run_dir, step)
    by_workspace = cohort.get("by_workspace")
    if not isinstance(by_workspace, dict) or len(by_workspace) < 2:
        return []
    lines = ["", f"### {step.id} workspaces", ""]
    for name, raw in by_workspace.items():
        if not isinstance(raw, dict):
            continue
        lines.append(
            f"- `{name}`: accepted={raw.get('accepted', 0)} ready={raw.get('ready', 0)} "
            f"peak={raw.get('peak_active', 0)} barrier={raw.get('barrier', 0)} "
            f"timeout={raw.get('timeout', 0)} unknown={raw.get('unknown', 0)}"
        )
    return lines


def _exit_reasons(run_dir: Path, step: Step) -> dict[str, int]:
    reasons = {"barrier": 0, "timeout": 0, "unknown": 0}
    directory = step_dir(run_dir, step.id)
    if not directory.is_dir():
        return reasons
    for path in directory.glob("*.record.json"):
        payload = read_json(path)
        if payload.get("submit") != "accepted":
            continue
        reason = payload.get("exit_reason")
        if reason == "barrier":
            reasons["barrier"] += 1
        elif reason == "timeout":
            reasons["timeout"] += 1
        else:
            reasons["unknown"] += 1
    return reasons


def _cohort(run_dir: Path, step: Step) -> dict[str, object]:
    path = cohort_path(run_dir, step.id)
    if not path.is_file():
        return {}
    return read_json(path)


def _seconds(value: object) -> str:
    number = _number(value)
    if number is None:
        return "unknown"
    return f"{number:.3f}s"


def _failures(run_dir: Path, step: Step) -> list[str]:
    directory = step_dir(run_dir, step.id)
    if not directory.is_dir():
        return []
    lines: list[str] = []
    for path in sorted(directory.glob("*.record.json")):
        payload = read_json(path)
        errors = payload.get("platform_errors")
        if isinstance(errors, list):
            lines.extend(f"- `{payload.get('job_name')}`: {redact(str(item))}" for item in errors)
    return lines


def _chart_row(group: str, run_dir: Path, step: Step) -> tuple[str, float | None]:
    if group == "gym":
        return gym_chart_row(run_dir, step)
    if group == "barrier":
        value = _cohort(run_dir, step).get("peak_active", 0)
        return step.id, _number(value) or 0
    return step.id, _leading_float(_stats(run_dir, step)["achieved"])


def _leading_float(value: object) -> float | None:
    if not isinstance(value, str):
        return None
    token = value.split(" ", 1)[0]
    try:
        return _number(float(token))
    except ValueError:
        return None


def _chart(title: str, rows: list[tuple[str, float | None]]) -> str:
    width = 640
    row_height = 28
    height = 36 + row_height * max(len(rows), 1)
    peak = max((value for _, value in rows if value is not None), default=1.0) or 1.0
    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" role="img">',
        f"<title>{html.escape(title)}</title>",
    ]
    for index, (label, value) in enumerate(rows):
        y = 28 + index * row_height
        parts.append(f'<text x="8" y="{y + 14}" font-size="12">{html.escape(label)}</text>')
        if value is None:
            parts.append(f'<text x="148" y="{y + 13}" font-size="12">unavailable</text>')
            continue
        bar = int((width - 180) * (value / peak))
        parts.append(
            f'<rect x="140" y="{y}" width="{bar}" height="16" fill="#333"></rect>'
            f'<text x="{148 + bar}" y="{y + 13}" font-size="12">{value:g}</text>'
        )
    parts.append("</svg>\n")
    return "".join(parts)


def _html(markdown: str, charts: dict[str, str]) -> str:
    body = ["<article>"]
    for block in markdown.split("\n\n"):
        body.append(f"<pre>{html.escape(block)}</pre>")
    for chart in charts.values():
        body.append(chart)
    body.append("</article>")
    document = (
        '<!DOCTYPE html><html><head><meta charset="utf-8"><title>Stress report</title>'
        "<style>body{font-family:sans-serif;margin:2rem} pre{white-space:pre-wrap}</style>"
        f"</head><body>{''.join(body)}</body></html>\n"
    )
    if "<script" in document.lower():
        raise ReportError("report HTML must not contain a script")
    return document


def _text(value: object, fallback: str) -> str:
    if value is None:
        return fallback
    return str(value)


def _number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)
    except OverflowError:
        return None
    return number if math.isfinite(number) else None


def _jobs_per_second(started: list[float], finished: list[float], completed: int) -> str:
    if completed == 0 or not started or not finished:
        return ""
    span = max(finished) - min(started)
    if span <= 0:
        return ""
    return f"{completed / span:.3f} jobs/s"


def _ops_per_second(values: list[float]) -> str:
    mean = _mean(values)
    if not mean:
        return ""
    return f"{mean} ops/s"


def _mean(values: list[float]) -> str:
    if not values:
        return ""
    return f"{mean(values):.3f}"
