# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Local bundle layout. The cluster is not required to read these files."""

from __future__ import annotations

import json
from os import replace
from pathlib import Path
from tempfile import NamedTemporaryFile

from config import Step, Sweep, restore_step
from job_profile import ProfileFacts
from names import is_run_workspace, legacy_workspace_names, workspace_names

MEASUREMENT_FIELDS = (
    "kind",
    "count",
    "duration_seconds",
    "service",
    "rate_per_second",
    "timeout_seconds",
    "workspaces",
)
EXECUTION_FIELDS = (
    "image",
    "worker_digest",
    "workspace_names",
    "cpu_request",
    "memory_request",
    "cpu_limit",
    "memory_limit",
    "profile_name",
    "profile_provider",
    "profile_backend",
    "payload_bytes",
)


def step_dir(run_dir: Path, step_id: str) -> Path:
    return run_dir / "steps" / step_id


def record_path(run_dir: Path, step_id: str, job_name: str) -> Path:
    return step_dir(run_dir, step_id) / f"{job_name}.record.json"


def history_path(run_dir: Path, step_id: str, job_name: str) -> Path:
    return step_dir(run_dir, step_id) / f"{job_name}.jsonl"


def gym_trials_path(run_dir: Path, step_id: str, job_name: str) -> Path:
    return step_dir(run_dir, step_id) / f"{job_name}.trials.jsonl"


def gym_summary_path(run_dir: Path, step_id: str, job_name: str) -> Path:
    return step_dir(run_dir, step_id) / f"{job_name}.summary.json"


def gym_timeseries_path(run_dir: Path, step_id: str) -> Path:
    return step_dir(run_dir, step_id) / "status_timeseries.jsonl"


def marker_path(run_dir: Path, step_id: str) -> Path:
    return step_dir(run_dir, step_id) / "complete.json"


def write_json(path: Path, payload: dict[str, object]) -> None:
    encoded = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as temporary:
        temp_path = Path(temporary.name)
        try:
            temporary.write(encoded)
            temporary.close()
            replace(temp_path, path)
        finally:
            temp_path.unlink(missing_ok=True)


def read_json(path: Path) -> dict[str, object]:
    loaded = json.loads(path.read_text())
    if not isinstance(loaded, dict):
        raise ValueError(f"{path} is not an object")
    return {str(key): value for key, value in loaded.items()}


def marker_matches(
    run_dir: Path, step: Step, *, workspaces: int | None = None, inputs: dict[str, str] | None = None
) -> bool:
    """A step is finished only when its marker stores the loaded measurement."""
    path = marker_path(run_dir, step.id)
    if not path.is_file() or (step.kind == "barrier" and not cohort_path(run_dir, step.id).is_file()):
        return False
    return measurement_matches(read_json(path), step, workspaces=workspaces, inputs=inputs)


def measurement_matches(
    stored: dict[str, object], step: Step, *, workspaces: int | None = None, inputs: dict[str, str] | None = None
) -> bool:
    expected = step.measurement()
    if workspaces is not None:
        expected = {**expected, "workspaces": workspaces}
    return all(_marker_value(stored, field) == expected[field] for field in expected) and all(
        stored.get(key) == value for key, value in (inputs or {}).items()
    )


def execution_inputs(
    sweep: Sweep, step: Step, image: str | None, worker_digest: str, profile: ProfileFacts | None
) -> dict[str, str]:
    if step.kind != "gym" and image is None:
        return {}
    if step.kind == "gym" and image is None and profile is None:
        return {}
    inputs: dict[str, str] = {
        "image": "" if step.kind == "gym" else (image or ""),
        "worker_digest": worker_digest if step.kind in {"barrier", "hammer"} else "",
    }
    if step.kind in sweep.pods:
        inputs.update(sweep.pods[step.kind].measurement())
    if profile is not None:
        inputs.update(profile_name=profile.name, profile_provider=profile.provider, profile_backend=profile.backend)
    if step.service == "files":
        inputs["payload_bytes"] = str(sweep.payload_bytes)
    return inputs


def _marker_value(stored: dict[str, object], field: str) -> object:
    if field == "workspaces":
        return stored.get(field, 1)
    return stored.get(field)


def cohort_path(run_dir: Path, step_id: str) -> Path:
    return step_dir(run_dir, step_id) / "cohort.json"


def measured_step(run_dir: Path, step: Step) -> Step:
    stored = recorded_measurement(run_dir, step.id)
    return restore_step(step.id, stored) if stored else step


def recorded_measurement(run_dir: Path, step_id: str) -> dict[str, object]:
    for name in ("measurement.json", "complete.json"):
        path = step_dir(run_dir, step_id) / name
        if path.is_file():
            return read_json(path)
    return {}


def attempt_workspaces(run_dir: Path, run_key: str, step: Step) -> list[str]:
    directory = step_dir(run_dir, step.id)
    stored = recorded_measurement(run_dir, step.id)
    if stored:
        workspaces = stored.get("workspace_names")
        if isinstance(workspaces, list) and workspaces:
            for expected in (
                workspace_names(run_key, len(workspaces)),
                legacy_workspace_names(run_key, len(workspaces)),
            ):
                if workspaces == expected:
                    return expected
        return legacy_workspace_names(run_key, restore_step(step.id, stored).workspaces)
    observed = [read_json(path).get("workspace") for path in directory.glob("*.record.json")]
    return list(dict.fromkeys(name for name in observed if isinstance(name, str) and is_run_workspace(run_key, name)))
