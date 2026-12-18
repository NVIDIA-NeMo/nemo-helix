# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The chart's `cpu/task-image-build` Jobs profile, which queues a taskset's task-builder Jobs."""

import shutil
import subprocess
from pathlib import Path

import pytest
import yaml
from nemo_evals.config import EvaluatorConfig
from nemo_helix_plugin.jobs.execution_profiles import KubernetesJobExecutionProfile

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


def _build_executors(config: dict) -> list[dict]:
    executors = config.get("jobs", {}).get("executors") or []
    return [e for e in executors if (e["provider"], e["profile"]) == ("cpu", "task-image-build")]


def test_task_builder_jobs_run_on_a_profile_that_queues_them() -> None:
    config = _platform_config()

    [executor] = _build_executors(config)
    profile = KubernetesJobExecutionProfile.model_validate(executor)
    defaults = config["jobs"]["executor_defaults"]["kubernetes_job"]
    replaced = ("max_active_jobs", "resources")
    assert {k: v for k, v in executor["config"].items() if k not in replaced} == {
        k: v for k, v in defaults.items() if k not in replaced
    }
    assert profile.config.max_active_jobs == 4
    # Requested, so the scheduler counts what the builders use: Jobs sizes the pod from the profile alone.
    assert profile.config.resources.requests.memory == "256Mi"
    assert profile.config.resources.limits.memory == "1Gi"
    assert EvaluatorConfig.model_validate(config["evals"]).task_image_build_executor_profile == "task-image-build"


def test_the_limit_comes_from_values() -> None:
    config = _platform_config({"evals": {"taskImageBuildProfile": {"maxActiveJobs": 10}}})

    [executor] = _build_executors(config)
    assert executor["config"]["max_active_jobs"] == 10


def test_a_configured_profile_replaces_the_charts() -> None:
    own = {"provider": "cpu", "profile": "task-image-build", "backend": "kubernetes_job", "config": {}}
    config = _platform_config({"platformConfig": {"jobs": {"executors": [own]}}})

    assert _build_executors(config) == [own]


def test_disabled_the_builds_stay_on_the_default_profile() -> None:
    config = _platform_config({"evals": {"taskImageBuildProfile": {"enabled": False}}})

    assert _build_executors(config) == []
    assert EvaluatorConfig.model_validate(config["evals"]).task_image_build_executor_profile == "default"


def test_an_install_that_kept_its_own_base_config_still_queues_its_builds() -> None:
    """Upgraded with a `baseHelixConfig` copied before the profile existed, which never names it."""
    base = yaml.safe_load((HELM_DIR / "values.yaml").read_text())["baseHelixConfig"]
    old_base = "\n".join(line for line in base.splitlines() if "task_image_build_executor_profile" not in line)
    config = _platform_config({"baseHelixConfig": old_base})

    assert [executor["profile"] for executor in _build_executors(config)] == ["task-image-build"]
    assert EvaluatorConfig.model_validate(config["evals"]).task_image_build_executor_profile == "task-image-build"


def test_an_operators_own_choice_of_profile_is_kept() -> None:
    config = _platform_config({"platformConfig": {"evals": {"task_image_build_executor_profile": "default"}}})

    assert EvaluatorConfig.model_validate(config["evals"]).task_image_build_executor_profile == "default"
