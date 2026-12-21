# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Load ``sweep.yaml``. The file is the only list of stress measurements."""

from __future__ import annotations

import math
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Literal

import yaml
from names import NameError, check_token, job_name, resource_name

Kind = Literal["exit", "idle", "hammer", "barrier", "gym"]
Service = Literal["files", "secrets", "auth"]
GymEnvironment = Literal["mcqa", "math_with_judge"]
GymEnvironmentMode = Literal["colocated"]
GymModelMode = Literal["igw_mock", "gateway_model"]
_KINDS = ("exit", "idle", "hammer", "barrier", "gym")
_SERVICES = ("files", "secrets", "auth")
_GYM_ENVIRONMENTS = ("mcqa", "math_with_judge")
_GYM_ENV_MODES = ("colocated",)
_GYM_MODEL_MODES = ("igw_mock", "gateway_model")
_DEFAULT_PAYLOAD_BYTES = 1024
_DEFAULT_MOCK_PREFIX = "igw-mock-"
_DEFAULT_GYM_TASKS_PER_JOB = 2
_DEFAULT_GYM_REPEATS = 1
_DEFAULT_GYM_EVAL_CONCURRENCY = 2
_DEFAULT_GYM_STARTUP_TIMEOUT_S = 600
_DEFAULT_GYM_COLLECTION_TIMEOUT_S = 180
_DEFAULT_GYM_SUBMIT_CONCURRENCY = 16
_DEFAULT_GYM_CLEANUP_CONCURRENCY = 16
_DEFAULT_GYM_POLL_SECONDS = 2.0


class ConfigError(ValueError):
    """The sweep file or a ``--step`` value cannot be used."""


@dataclass(frozen=True)
class PodSize:
    cpu_request: str
    memory_request: str
    cpu_limit: str
    memory_limit: str

    def measurement(self) -> dict[str, str]:
        return {
            "cpu_request": self.cpu_request,
            "memory_request": self.memory_request,
            "cpu_limit": self.cpu_limit,
            "memory_limit": self.memory_limit,
        }


@dataclass(frozen=True)
class Step:
    id: str
    kind: Kind
    count: int
    duration_seconds: int | None
    service: Service | None
    rate_per_second: float | None
    timeout_seconds: int | None = None
    workspaces: int = 1
    environment: GymEnvironment | None = None
    environment_mode: GymEnvironmentMode | None = None
    model_mode: GymModelMode | None = None
    model_name: str | None = None
    tasks_per_job: int | None = None
    num_repeats: int | None = None
    eval_concurrency: int | None = None
    startup_timeout_s: int | None = None
    collection_timeout_s: int | None = None
    submit_concurrency: int | None = None
    cleanup_concurrency: int | None = None
    poll_seconds: float | None = None

    def measurement(self) -> dict[str, object]:
        """Fields that decide whether a stored result is still current."""
        base: dict[str, object] = {
            "kind": self.kind,
            "count": self.count,
            "duration_seconds": self.duration_seconds,
            "service": self.service,
            "rate_per_second": self.rate_per_second,
            "timeout_seconds": self.timeout_seconds,
            "workspaces": self.workspaces,
        }
        if self.kind == "gym":
            base.update(
                environment=self.environment,
                environment_mode=self.environment_mode,
                model_mode=self.model_mode,
                model_name=self.model_name,
                tasks_per_job=self.tasks_per_job,
                num_repeats=self.num_repeats,
                eval_concurrency=self.eval_concurrency,
                startup_timeout_s=self.startup_timeout_s,
                collection_timeout_s=self.collection_timeout_s,
                submit_concurrency=self.submit_concurrency,
                cleanup_concurrency=self.cleanup_concurrency,
                poll_seconds=self.poll_seconds,
            )
        return base


@dataclass(frozen=True)
class Sweep:
    run_key: str
    payload_bytes: int
    pods: dict[str, PodSize]
    steps: tuple[Step, ...]
    image: str | None = None
    internal_base_url: str | None = None
    mock_prefix: str = _DEFAULT_MOCK_PREFIX

    def step(self, step_id: str) -> Step:
        found = [item for item in self.steps if item.id == step_id]
        if not found:
            known = ", ".join(item.id for item in self.steps)
            raise ConfigError(f"unknown step {step_id!r}; configured steps: {known}")
        return found[0]


def _mapping(value: object, label: str) -> dict[str, object]:
    if not isinstance(value, dict):
        raise ConfigError(f"{label} must be a mapping")
    return {str(key): item for key, item in value.items()}


def _text(value: object, label: str) -> str:
    if not isinstance(value, str) or not value:
        raise ConfigError(f"{label} must be a non-empty string")
    return value


def _positive_int(value: object, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ConfigError(f"{label} must be a positive integer")
    return value


def _pod(value: object, kind: str) -> PodSize:
    raw = _mapping(value, f"pods.{kind}")
    return PodSize(
        cpu_request=_text(raw.get("cpu_request"), f"pods.{kind}.cpu_request"),
        memory_request=_text(raw.get("memory_request"), f"pods.{kind}.memory_request"),
        cpu_limit=_text(raw.get("cpu_limit"), f"pods.{kind}.cpu_limit"),
        memory_limit=_text(raw.get("memory_limit"), f"pods.{kind}.memory_limit"),
    )


def _positive_float(value: object, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0 or not math.isfinite(value):
        raise ConfigError(f"{label} must be a finite, positive number")
    return float(value)


def _kind(value: object) -> Kind:
    if value == "exit":
        return "exit"
    if value == "idle":
        return "idle"
    if value == "hammer":
        return "hammer"
    if value == "barrier":
        return "barrier"
    if value == "gym":
        return "gym"
    raise ConfigError(f"kind must be one of {', '.join(_KINDS)}")


def _service(value: object) -> Service:
    if value == "files":
        return "files"
    if value == "secrets":
        return "secrets"
    if value == "auth":
        return "auth"
    raise ConfigError(f"service must be one of {', '.join(_SERVICES)}")


def _gym_environment(value: object, step_id: str) -> GymEnvironment:
    if value == "mcqa":
        return "mcqa"
    if value == "math_with_judge":
        return "math_with_judge"
    raise ConfigError(f"{step_id} environment must be one of {', '.join(_GYM_ENVIRONMENTS)}")


def _gym_environment_mode(value: object, step_id: str) -> GymEnvironmentMode:
    if value == "colocated":
        return "colocated"
    raise ConfigError(
        f"{step_id} environment_mode must be one of {', '.join(_GYM_ENV_MODES)}; "
        "sandboxed Gym execution is chosen by the deployment and is not wired into this harness yet"
    )


def _gym_model_mode(value: object, step_id: str) -> GymModelMode:
    if value == "igw_mock":
        return "igw_mock"
    if value == "gateway_model":
        return "gateway_model"
    raise ConfigError(f"{step_id} model_mode must be one of {', '.join(_GYM_MODEL_MODES)}")


def _step(value: object, seen: set[str]) -> Step:
    raw = _mapping(value, "step")
    step_id = _text(raw.get("id"), "step id")
    check_token(step_id, "step id")
    if step_id in seen:
        raise ConfigError(f"duplicate step id {step_id!r}")
    seen.add(step_id)
    kind = _kind(raw.get("kind"))
    count = _positive_int(raw.get("count"), f"{step_id} count")
    duration: int | None = None
    service: Service | None = None
    rate: float | None = None
    timeout: int | None = None
    workspaces: int = 1
    if "workspaces" in raw:
        workspaces = _positive_int(raw.get("workspaces"), f"{step_id} workspaces")
    if kind in ("idle", "hammer"):
        duration = _positive_int(raw.get("duration_seconds"), f"{step_id} duration_seconds")
    if kind == "barrier":
        timeout = _positive_int(raw.get("timeout_seconds"), f"{step_id} timeout_seconds")
    if kind == "hammer":
        service = _service(raw.get("service"))
        rate = _positive_float(raw.get("rate_per_second"), f"{step_id} rate_per_second")
    environment: GymEnvironment | None = None
    environment_mode: GymEnvironmentMode | None = None
    model_mode: GymModelMode | None = None
    model_name: str | None = None
    tasks_per_job: int | None = None
    num_repeats: int | None = None
    eval_concurrency: int | None = None
    startup_timeout_s: int | None = None
    collection_timeout_s: int | None = None
    submit_concurrency: int | None = None
    cleanup_concurrency: int | None = None
    poll_seconds: float | None = None
    if kind == "gym":
        environment = _gym_environment(raw.get("environment", "mcqa"), step_id)
        environment_mode = _gym_environment_mode(raw.get("environment_mode", "colocated"), step_id)
        model_mode = _gym_model_mode(raw.get("model_mode", "igw_mock"), step_id)
        if raw.get("model_name") is not None:
            model_name = _text(raw.get("model_name"), f"{step_id} model_name")
        elif model_mode == "gateway_model":
            raise ConfigError(f"{step_id} model_name is required when model_mode is 'gateway_model'")
        tasks_per_job = _positive_int(raw.get("tasks_per_job", _DEFAULT_GYM_TASKS_PER_JOB), f"{step_id} tasks_per_job")
        num_repeats = _positive_int(raw.get("num_repeats", _DEFAULT_GYM_REPEATS), f"{step_id} num_repeats")
        eval_concurrency = _positive_int(
            raw.get("eval_concurrency", _DEFAULT_GYM_EVAL_CONCURRENCY), f"{step_id} eval_concurrency"
        )
        startup_timeout_s = _positive_int(
            raw.get("startup_timeout_s", _DEFAULT_GYM_STARTUP_TIMEOUT_S), f"{step_id} startup_timeout_s"
        )
        collection_timeout_s = _positive_int(
            raw.get("collection_timeout_s", _DEFAULT_GYM_COLLECTION_TIMEOUT_S), f"{step_id} collection_timeout_s"
        )
        submit_concurrency = _positive_int(
            raw.get("submit_concurrency", _DEFAULT_GYM_SUBMIT_CONCURRENCY), f"{step_id} submit_concurrency"
        )
        cleanup_concurrency = _positive_int(
            raw.get("cleanup_concurrency", _DEFAULT_GYM_CLEANUP_CONCURRENCY), f"{step_id} cleanup_concurrency"
        )
        poll_seconds = _positive_float(raw.get("poll_seconds", _DEFAULT_GYM_POLL_SECONDS), f"{step_id} poll_seconds")
    return Step(
        id=step_id,
        kind=kind,
        count=count,
        duration_seconds=duration,
        service=service,
        rate_per_second=rate,
        timeout_seconds=timeout,
        workspaces=workspaces,
        environment=environment,
        environment_mode=environment_mode,
        model_mode=model_mode,
        model_name=model_name,
        tasks_per_job=tasks_per_job,
        num_repeats=num_repeats,
        eval_concurrency=eval_concurrency,
        startup_timeout_s=startup_timeout_s,
        collection_timeout_s=collection_timeout_s,
        submit_concurrency=submit_concurrency,
        cleanup_concurrency=cleanup_concurrency,
        poll_seconds=poll_seconds,
    )


def restore_step(step_id: str, measurement: dict[str, object]) -> Step:
    return _step({**measurement, "id": step_id}, set())


def load_sweep(path: Path) -> Sweep:
    """Parse a sweep file and reject names that cannot be submitted."""
    try:
        return _load_sweep(path)
    except NameError as exc:
        raise ConfigError(str(exc)) from exc
    except yaml.YAMLError as exc:
        raise ConfigError(f"invalid YAML in {path}: {exc}") from exc


def _load_sweep(path: Path) -> Sweep:
    loaded = yaml.safe_load(path.read_text())
    raw = _mapping(loaded, "sweep")
    run_key = _text(raw.get("run_key"), "run_key")
    check_token(run_key, "run key")
    resource_name(run_key)
    steps_raw = raw.get("steps")
    if not isinstance(steps_raw, list) or not steps_raw:
        raise ConfigError("steps must be a non-empty list")
    seen: set[str] = set()
    steps = tuple(_step(item, seen) for item in steps_raw)
    only_gym = all(step.kind == "gym" for step in steps)
    if "payload_bytes" in raw:
        payload_bytes = _positive_int(raw.get("payload_bytes"), "payload_bytes")
    elif only_gym:
        payload_bytes = _DEFAULT_PAYLOAD_BYTES
    else:
        payload_bytes = _positive_int(raw.get("payload_bytes"), "payload_bytes")
    image = _text(raw.get("image"), "image") if "image" in raw else None
    internal_base_url = _text(raw.get("internal_base_url"), "internal_base_url") if "internal_base_url" in raw else None
    mock_prefix = _text(raw.get("mock_prefix"), "mock_prefix") if "mock_prefix" in raw else _DEFAULT_MOCK_PREFIX
    pods_raw = (
        _mapping(raw.get("pods", {}), "pods") if only_gym and "pods" not in raw else _mapping(raw.get("pods"), "pods")
    )
    pods = {kind: _pod(pods_raw.get(kind), kind) for kind in _KINDS if kind in pods_raw}
    if "barrier" not in pods and "idle" in pods:
        pods["barrier"] = pods["idle"]
    for step in steps:
        if step.kind != "gym" and step.kind not in pods:
            raise ConfigError(f"{step.id} requires pods.{step.kind}")
        check_job_names(run_key, step)
    return Sweep(
        run_key=run_key,
        payload_bytes=payload_bytes,
        pods=pods,
        steps=steps,
        image=image,
        internal_base_url=internal_base_url,
        mock_prefix=mock_prefix,
    )


def override_run_key(sweep: Sweep, run_key: str | None) -> Sweep:
    """Use a CLI run key when one is provided."""
    if run_key is None or run_key == sweep.run_key:
        return sweep
    check_token(run_key, "run key")
    resource_name(run_key)
    for step in sweep.steps:
        check_job_names(run_key, step)
    return replace(sweep, run_key=run_key)


def select_step(sweep: Sweep, step_id: str | None) -> Step | None:
    """Return the named step, or None when ``--step`` is omitted."""
    if step_id is None:
        return None
    return sweep.step(step_id)


def sweep_files(directory: Path) -> list[Path]:
    """Sweep files in ``directory``, in name order. Subdirectories are not searched."""
    return sorted(path for path in directory.glob("*.yaml") if path.is_file())


def format_catalog(label: str, sweep: Sweep) -> str:
    """One sweep and its steps, for ``list``."""
    lines = [label, f"  run_key: {sweep.run_key}"]
    if sweep.image is not None:
        lines.append(f"  image: {sweep.image}")
    if sweep.internal_base_url is not None:
        lines.append(f"  internal_base_url: {sweep.internal_base_url}")
    lines.extend(f"  {_step_line(step)}" for step in sweep.steps)
    return "\n".join(lines)


def _step_line(step: Step) -> str:
    parts = [step.id, step.kind, f"count={step.count}"]
    if step.duration_seconds is not None:
        parts.append(f"duration={step.duration_seconds}s")
    if step.service is not None:
        parts.append(f"service={step.service}")
    if step.rate_per_second is not None:
        rate = int(step.rate_per_second) if step.rate_per_second == int(step.rate_per_second) else step.rate_per_second
        parts.append(f"rate={rate}/s")
    if step.timeout_seconds is not None:
        parts.append(f"timeout={step.timeout_seconds}s")
    if step.kind == "gym":
        if step.environment is not None:
            parts.append(f"env={step.environment}")
        if step.environment_mode is not None:
            parts.append(f"mode={step.environment_mode}")
        if step.model_mode is not None:
            parts.append(f"model={step.model_mode}")
        if step.tasks_per_job is not None:
            parts.append(f"tasks={step.tasks_per_job}")
        if step.num_repeats is not None:
            parts.append(f"repeats={step.num_repeats}")
        if step.eval_concurrency is not None:
            parts.append(f"eval_concurrency={step.eval_concurrency}")
        if step.submit_concurrency is not None:
            parts.append(f"submit_concurrency={step.submit_concurrency}")
    if step.kind == "barrier" or step.workspaces != 1:
        parts.append(f"workspaces={step.workspaces}")
    return " ".join(parts)


def check_job_names(run_key: str, step: Step) -> None:
    total = step.count * step.workspaces
    job_name(run_key, step.id, 1, total)
    job_name(run_key, step.id, total, total)
