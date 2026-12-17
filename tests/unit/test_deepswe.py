# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Offline contracts for the customer DeepSWE example."""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "plugins/nemo-evals/examples"))
from deepswe_gym import deepswe as ds  # noqa: E402


def row(task_id):
    return {
        "task_id": task_id,
        "verifier_metadata": {"task_id": task_id},
        "image": "example",
        "subset": "deepswe-v1.1",
        "split": "test",
        "responses_create_params": {"input": [{"role": "user", "content": "Do this"}]},
    }


def test_public_task_mapping():
    tasks, mapping = ds.discover([row(i) for i in ds.PILOT], ds.PILOT)
    assert len({t.id for t in tasks}) == 3
    for i, (task, entry) in enumerate(zip(tasks, mapping, strict=True)):
        assert entry == dict(task_id=ds.PILOT[i], sdk_task_id=task.id, _ng_task_index=i, _ng_rollout_index=0)
        assert "gym_dataset_path" not in task.metadata


@pytest.mark.parametrize("ids", [(), ("other",), ("a", "a"), ("a", "b")])
def test_reject_missing_unknown_or_duplicate_ids(ids):
    with pytest.raises(ValueError):
        ds.discover([row(i) for i in ids], ("a",))


def test_secret_fields_are_never_published():
    for extra in (
        {"solution": "secret"},
        {"verifier_metadata": {"task_id": "a", "grader": "private"}},
        {"responses_create_params": {"input": [], "hidden": "answer"}},
    ):
        with pytest.raises(ValueError):
            ds.discover([row("a") | extra], ("a",))


def test_deadlines():
    d = ds.DeadlineBudget()
    assert (d.max_exec_timeout_s, d.episode_s, d.sandbox_ttl_s, d.min_window_s) == (5490, 8600, 9000, 8960)
    assert (d.host_ttl_s, d.step_ttl_s, d.cleanup_bound_s) == (10440, 10860, 11340)
    with pytest.raises(ValueError):
        ds.DeadlineBudget(collection_window_s=8959)
    with pytest.raises(ValueError):
        d.check_manifest(10800, 1800)


@pytest.fixture
def package(tmp_path):
    inputs = tmp_path / "source"
    for name in ds.ASSETS:
        path = inputs / "tasks" / "a" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("private")
    for name in ds.SERVER_FILES:
        path = inputs / ds.SERVER / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("# staged")
    wheel = tmp_path / ds.WHEEL_NAME
    wheel.write_bytes(b"wheel fixture for listing validation")
    ds.package_environment(tmp_path / "env", inputs, inputs, ("a",), 1, ds.DeadlineBudget(), wheel)
    return tmp_path / "env"


def test_golden_inventory_and_broker(package):
    inventory = ds.inventory(package)
    ds.verify(package, inventory, ("a",))
    assert len([p for p in inventory if p.startswith("tasks/")]) == 7
    assert not any("codex" in p or p.endswith(".jsonl") for p in inventory)
    text = (package / ds.SERVER_CONFIG).read_text()
    assert "helix_broker" in text and "provider_options" not in text
    assert "model_server" not in text and "expected_task_count: 1" in text
    assert "inconclusive_verification_retries: 0" in text


@pytest.mark.parametrize("name", ["app.py", "pyproject.toml", "requirements.txt", "task_store.py", "task_schema.py"])
def test_missing_duplicate_or_modified_server(package, name):
    inventory = ds.inventory(package)
    path = package / ds.SERVER / name
    if name in ("app.py", "pyproject.toml"):
        path.unlink()
    else:
        path.write_text("modified")
    with pytest.raises(ValueError):
        ds.verify(package, inventory, ("a",))


def test_reject_taskset_mismatch_and_hidden_files(package):
    with pytest.raises(ValueError):
        ds.verify(package, ds.inventory(package), ("other",))
    (package / "rows.jsonl").write_text("{}")
    with pytest.raises(ValueError):
        ds.verify(package, ds.inventory(package), ("a",))


def test_same_named_host_server_must_match_staged_package(tmp_path, monkeypatch, package):
    from sandboxed_gym.runtime import gym_host_runtime as host

    image = tmp_path / "gym"
    server = image / ds.SERVER
    server.mkdir(parents=True)
    (server / "app.py").write_text("# fallback")
    monkeypatch.setenv(host.IMAGE_GYM_SRC_ENV_KEY, str(image))
    hashes = ds.inventory(package)
    loaded = host.load_environment_package(package)
    approved = ds.digest(hashes)
    with pytest.raises(ValueError):
        host._verify_staged_package(loaded, approved)
    assert host._stage_packaged_servers_into_gym_checkout(loaded)
    host._verify_staged_package(loaded, approved)
    (server / "task_store.py").write_text("# tampered")
    with pytest.raises(ValueError):
        host._verify_staged_package(loaded, approved)
    with pytest.raises(ValueError):
        host._verify_staged_package(loaded, "0" * 64)


def test_golden_submission(package):
    from deepswe_gym import submit

    request = submit.golden_request("deepswe-e2e", "pilot", "id", "env", "suite", "0" * 64, 3)
    assert request.profile == "pilot"
    assert request.spec["target"]["model_type"] == "none"
    assert request.spec["target"]["bind_resources_server"] is False
    assert request.spec["target"]["env_secrets"] == {}
    assert request.spec["target"]["environment"] == "deepswe-e2e/env"


def test_submission_uses_approved_order_even_when_store_sorts_members():
    from types import SimpleNamespace

    from deepswe_gym import submit
    from nemo_evals.api.schemas import TaskRef

    tasks, _ = ds.discover([row("a"), row("b")], ("a", "b"))
    refs = [TaskRef(f"deepswe-e2e/{task.id}#{'0' * 64}") for task in tasks]
    received = SimpleNamespace(tasks=list(reversed(refs)))
    assert submit.ordered_refs(received, tasks) == refs
    received.tasks.pop()
    with pytest.raises(ValueError):
        submit.ordered_refs(received, tasks)
