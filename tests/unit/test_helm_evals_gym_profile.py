# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The chart's `cpu/gym` Jobs profile for colocated Gym evaluations."""

import shutil
import subprocess
from pathlib import Path

import pytest
import yaml
from nemo_evals.config import EvaluatorConfig
from nemo_helix_plugin.config import Runtime
from nemo_helix_plugin.jobs.constants import PERSISTENT_JOB_STORAGE_PATH_ENVVAR
from nemo_helix_plugin.jobs.execution_profiles import KubernetesJobExecutionProfile
from nhx.core.jobs.api.v2.jobs.endpoints import validate_job_spec
from nhx.core.jobs.app.providers import ContainerSpec, CPUExecutionProvider
from nhx.core.jobs.app.schemas import HelixJobEnvironmentVariable, HelixJobSpec, HelixJobStepSpec
from nhx.core.jobs.config import JobsServiceConfig
from nhx.core.jobs.controllers.backends.config import (
    get_default_executor_profiles_for_runtime,
    merge_executor_profiles,
)

ROOT = Path(__file__).parent.parent.parent
HELM_DIR = ROOT / "k8s" / "helm"
HELM_TEMPLATE_TIMEOUT_SECONDS = 60


def _platform_config(values: dict | None = None) -> dict:
    if shutil.which("helm") is None:
        pytest.skip("helm is required to render the NeMo Helix chart")

    completed = subprocess.run(
        ["helm", "template", "nemo-helix", str(HELM_DIR), "--namespace", "nhx", "--values", "-"],
        input=yaml.safe_dump(values or {}),
        check=True,
        capture_output=True,
        text=True,
        timeout=HELM_TEMPLATE_TIMEOUT_SECONDS,
    )
    config_map = next(
        document
        for document in yaml.safe_load_all(completed.stdout)
        if document and document["kind"] == "ConfigMap" and "config.yaml" in document.get("data", {})
    )
    return yaml.safe_load(config_map["data"]["config.yaml"])


def _gym_executors(config: dict) -> list[dict]:
    executors = config.get("jobs", {}).get("executors") or []
    return [e for e in executors if (e["provider"], e["profile"]) == ("cpu", "gym")]


def test_the_gym_profile_runs_as_cpu_default_with_its_own_resources() -> None:
    config = _platform_config()

    [executor] = _gym_executors(config)
    profile = KubernetesJobExecutionProfile.model_validate(executor)
    defaults = config["jobs"]["executor_defaults"]["kubernetes_job"]
    assert {k: v for k, v in executor["config"].items() if k != "resources"} == defaults
    assert profile.config.service_account_name == "nemo-helix-jobs"
    assert profile.config.resources.limits.ephemeral_storage == "16Gi"
    assert profile.config.resources.requests.cpu == "2"
    assert EvaluatorConfig.model_validate(config["evals"]).gym_job_executor_profile == "gym"


def test_kind_e2e_lowers_only_the_gym_cpu_request() -> None:
    kind_values = yaml.safe_load((ROOT / "e2e/k8s/values/kind.yaml").read_text())
    [kind] = _gym_executors(_platform_config(kind_values))
    [production] = _gym_executors(_platform_config())
    resources = kind["config"]["resources"]
    assert resources["requests"]["cpu"] == "500m"
    resources["requests"]["cpu"] = "2"
    assert resources == production["config"]["resources"]


def test_jobs_accepts_a_step_needing_job_storage_on_the_gym_profile() -> None:
    jobs = JobsServiceConfig.model_validate(_platform_config()["jobs"])
    profiles = merge_executor_profiles(
        jobs.executors,
        get_default_executor_profiles_for_runtime(Runtime.KUBERNETES, jobs.executor_defaults),
        runtime=Runtime.KUBERNETES,
    )
    step = HelixJobStepSpec(
        name="agent-evaluate",
        environment=[HelixJobEnvironmentVariable(name=PERSISTENT_JOB_STORAGE_PATH_ENVVAR, value="/storage")],
        executor=CPUExecutionProvider(profile="gym", container=ContainerSpec(image="nhx-gym-tasks")),
    )

    validate_job_spec(HelixJobSpec(steps=[step]), profiles)


def test_the_gym_profile_follows_executor_defaults_overrides() -> None:
    config = _platform_config(
        {"platformConfig": {"jobs": {"executor_defaults": {"kubernetes_job": {"node_selector": {"pool": "cpu"}}}}}}
    )

    [executor] = _gym_executors(config)
    assert executor["config"]["node_selector"] == {"pool": "cpu"}


def test_the_gym_profile_takes_resources_from_values() -> None:
    config = _platform_config({"evals": {"gymProfile": {"resources": {"limits": {"cpu": "16"}}}}})

    [executor] = _gym_executors(config)
    # Helm merges values, so keys left out keep the chart's.
    assert executor["config"]["resources"]["limits"] == {"cpu": "16", "memory": "8Gi", "ephemeral-storage": "16Gi"}


def test_a_configured_gym_profile_replaces_the_charts() -> None:
    own = {"provider": "cpu", "profile": "gym", "backend": "kubernetes_job", "config": {"max_active_jobs": 3}}
    config = _platform_config({"platformConfig": {"jobs": {"executors": [own]}}})

    assert _gym_executors(config) == [own]


def test_disabled_renders_no_gym_profile() -> None:
    config = _platform_config({"evals": {"gymProfile": {"enabled": False}}})

    assert _gym_executors(config) == []
    assert "gym_job_executor_profile" not in config["evals"]
