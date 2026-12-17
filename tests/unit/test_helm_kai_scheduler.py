# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The chart installs one scheduler for multi-node jobs, Volcano (default) or KAI, and renders only its settings."""

import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

HELM_DIR = Path(__file__).resolve().parents[2] / "k8s" / "helm"


def _helm(*set_args: str) -> subprocess.CompletedProcess:
    if shutil.which("helm") is None:
        pytest.skip("helm is required to render the NeMo Helix chart")
    args = [item for value in set_args for item in (("-f", value[2:]) if value.startswith("f:") else ("--set", value))]
    return subprocess.run(
        ["helm", "template", "customer", str(HELM_DIR), "-n", "helix", "--no-hooks", *args],
        capture_output=True,
        text=True,
        timeout=60,
    )


def _render(*set_args: str) -> tuple[dict, bool]:
    """The jobs platform config, and whether the controller can manage Volcano objects."""
    result = _helm(*set_args)
    assert result.returncode == 0, result.stderr
    resources = [resource for resource in yaml.safe_load_all(result.stdout) if resource]
    config = next(resource for resource in resources if "config.yaml" in resource.get("data", {}))
    rules = [
        rule
        for resource in resources
        if resource["kind"] in {"Role", "ClusterRole"}
        for rule in resource.get("rules", [])
    ]
    # The read-only `batch.volcano.sh jobs get` rule stays for every scheduler.
    manages_volcano = any(
        set(rule.get("apiGroups", [])) & {"scheduling.volcano.sh", "scheduling.incubator.k8s.io"}
        or (rule.get("apiGroups") == ["batch.volcano.sh"] and rule["verbs"] != ["get"])
        for rule in rules
    )
    # The chart creates no KAI queues and needs no PodGroup RBAC. KAI owns both.
    assert not any(resource["kind"] == "Queue" for resource in resources)
    assert not any("scheduling.run.ai" in rule.get("apiGroups", []) for rule in rules)
    return yaml.safe_load(config["data"]["config.yaml"])["jobs"], manages_volcano


def test_default_scheduler_is_volcano_and_renders_no_kai_settings() -> None:
    jobs, manages_volcano = _render()

    assert "distributed_scheduler" not in jobs
    assert "scheduler_name" not in jobs["executor_defaults"]["kubernetes_job"]
    assert manages_volcano


def test_kai_scheduler_renders_kai_settings_without_volcano_rbac() -> None:
    jobs, manages_volcano = _render("f:" + str(HELM_DIR / "ci" / "38-kai-scheduler.yaml"))

    assert jobs["distributed_scheduler"] == "kai"
    kubernetes_job = jobs["executor_defaults"]["kubernetes_job"]
    assert (kubernetes_job["scheduler_name"], kubernetes_job["queue"]) == ("kai-scheduler", "default-queue")
    assert kubernetes_job["queue_label_key"] == "kai.scheduler/queue"
    assert "priority_class_name" not in kubernetes_job
    assert kubernetes_job["ttl_seconds_waiting_for_capacity"] == 3600
    assert not manages_volcano


def test_kai_settings_are_configurable() -> None:
    jobs, _ = _render(
        "scheduling.scheduler=kai",
        "scheduling.kai.queue=team-a",
        "scheduling.kai.schedulerName=custom-kai",
        "scheduling.kai.waitForCapacitySeconds=null",
        "multinodeNetworking.aws.enabled=true",
    )

    kubernetes_job = jobs["executor_defaults"]["kubernetes_job"]
    assert (kubernetes_job["queue"], kubernetes_job["scheduler_name"]) == ("team-a", "custom-kai")
    assert "ttl_seconds_waiting_for_capacity" not in kubernetes_job
    assert kubernetes_job["enable_multi_node_networking"] is True


def test_kai_settings_for_nvidia_runai() -> None:
    jobs, _ = _render(
        "scheduling.scheduler=kai",
        "scheduling.kai.schedulerName=runai-scheduler",
        "scheduling.kai.queueLabelKey=runai/queue",
        "scheduling.kai.queue=helix",
        "scheduling.kai.priorityClassName=train",
    )

    job = jobs["executor_defaults"]["kubernetes_job"]
    assert (job["scheduler_name"], job["queue_label_key"], job["queue"]) == ("runai-scheduler", "runai/queue", "helix")
    assert job["priority_class_name"] == "train"


@pytest.mark.parametrize(
    ("set_args", "manages_volcano", "distributed_scheduler"),
    [
        (["scheduling.scheduler=none"], False, None),
        # The deprecated flag keeps its meaning for existing values.
        (["rbac.volcanoEnabled=false"], False, None),
        (["rbac.volcanoEnabled=true"], True, None),
        (["scheduling.scheduler=kai", "rbac.volcanoEnabled=false"], False, "kai"),
    ],
)
def test_scheduler_selects_volcano_rbac(
    set_args: list[str], manages_volcano: bool, distributed_scheduler: str | None
) -> None:
    jobs, volcano = _render(*set_args)

    assert volcano is manages_volcano
    assert jobs.get("distributed_scheduler") == distributed_scheduler


@pytest.mark.parametrize(
    ("set_args", "message"),
    [
        (["scheduling.scheduler=other"], "scheduling.scheduler must be 'volcano', 'kai' or 'none'"),
        (["scheduling.scheduler=kai", "scheduling.kai.queue="], "scheduling.kai.queue must be set"),
        (["scheduling.scheduler=kai", "scheduling.kai.schedulerName="], "scheduling.kai.schedulerName must be set"),
        (["scheduling.scheduler=kai", "scheduling.kai.queueLabelKey="], "scheduling.kai.queueLabelKey must be set"),
        (["scheduling.scheduler=kai", "rbac.volcanoEnabled=true"], "contradicts scheduling.scheduler"),
        (["scheduling.scheduler=none", "rbac.volcanoEnabled=true"], "contradicts scheduling.scheduler"),
    ],
)
def test_invalid_scheduler_values_fail_the_render(set_args: list[str], message: str) -> None:
    result = _helm(*set_args)

    assert result.returncode != 0
    assert message in result.stderr
