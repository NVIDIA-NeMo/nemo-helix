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


@pytest.fixture
def golden_smoke(monkeypatch, tmp_path):
    """Keep the real request, observation, checkpoint reconciliation and verdict logic."""
    import hashlib
    import json
    from types import SimpleNamespace
    from unittest.mock import Mock

    from deepswe_gym import driver, execution, reconcile

    rows = [row(i) for i in ds.PILOT]
    tasks, mapping = ds.discover(rows, ds.PILOT)
    approval = tmp_path / "approval.json"
    approval.write_text(json.dumps(dict(rows=rows, mapping=mapping, files={}, digest=ds.digest({}), concurrency=3)))
    sha = hashlib.sha256(approval.read_bytes()).hexdigest()
    workspace = driver.WORKSPACE
    client = Mock()
    client.require_workspace.return_value = workspace
    jobs = Mock()
    jobs.with_options.return_value = jobs.with_retry.return_value = jobs
    for module in (execution, driver, reconcile):
        monkeypatch.setattr(module, "JobsClient", Mock(from_client=Mock(return_value=jobs)))
    files = Mock()
    files.with_options.return_value = files
    monkeypatch.setattr(execution, "FilesClient", Mock(from_client=Mock(return_value=files)))
    refs = [SimpleNamespace(root=f"{workspace}/{task.id}#{'a' * 64}") for task in tasks]
    monkeypatch.setattr(execution, "approved_refs", Mock(return_value=refs))
    parent = SimpleNamespace(
        id="job",
        attempt_id="attempt",
        status="completed",
        name="deepswe-smoke",
        custom_fields=dict(deepswe_run="smoke"),
        workspace=workspace,
        output_location="output-smoke",
        spec=dict(
            target=dict(
                model_type="none",
                environment=workspace + "/deepswe-env-" + sha[:16],
                env_vars=dict(NHX_GYM_ENVIRONMENT_SHA256=ds.digest({})),
                num_repeats=1,
                concurrency=3,
                start_not_after="2026-01-01T00:00:00Z",
            )
        ),
    )
    submit = Mock(return_value=parent)
    monkeypatch.setattr(execution, "submit_once", submit)
    jobs.get_job.return_value.data.return_value = parent
    attempt = SimpleNamespace(workspace=workspace, job="job", id="attempt", seq=0, is_current=True, status="completed")
    jobs.get_job_attempt.return_value.data.return_value = attempt
    jobs.list_attempt_steps.return_value.page.return_value.items = [
        SimpleNamespace(job_id="job", attempt_id="attempt", name=name, status="completed")
        for name in ("stage-environment", "agent-evaluate")
    ]
    recovered = Mock(
        task_ids=[t.id for t in tasks],
        rows={
            i: dict(
                _nhx_launches=dict(verifier="confirmed"),
                _nhx_episode_ids=dict(verifier=str(i)),
                reward=1,
                response=dict(output=[]),
                evaluation_completed=True,
                verification_attempts=1,
                _nhx_collector_record=dict(reward=1),
            )
            for i in range(3)
        },
        teardown=dict(host_closed=True, episodes_closed=True, episode_counts=dict(agent=0, verifier=3)),
    )
    monkeypatch.setattr(reconcile, "read_checkpoints", Mock(return_value=recovered))
    monkeypatch.setattr(reconcile, "bundle_scores", Mock(return_value=dict.fromkeys(recovered.task_ids, 1)))

    def run(**kwargs):
        return execution.run_golden(client, approval, sha, "smoke", "deepswe-golden", tmp_path, **kwargs)

    return SimpleNamespace(
        run=run, submit=submit, files=files, jobs=jobs, attempt=attempt, parent=parent, recovered=recovered
    )


def test_direct_golden_uses_one_bounded_submission_and_private_output(golden_smoke):
    smoke = golden_smoke
    result = smoke.run()
    assert result["checkpoint_count"] == result["conclusive"] == result["solved"] == 3
    smoke.files.create_fileset.assert_called_once()
    smoke.submit.assert_called_once()
    body = smoke.submit.call_args.args[2]
    assert body.output_location == smoke.files.create_fileset.call_args.kwargs["body"].name == "output-smoke"
    assert body.spec["target"]["start_not_after"]
    assert body.spec["target"]["model_type"] == "none"
    assert body.spec["tasks"] == [f"deepswe-e2e/{i}#{'a' * 64}" for i in smoke.recovered.task_ids]
    smoke.recovered.check_step_pods.assert_called_once()


@pytest.mark.parametrize("gap", ["no_rows", "missing_row", "teardown", "host", "launch", "usage", "rerun", "model"])
def test_three_sdk_passes_cannot_hide_missing_golden_evidence(golden_smoke, gap):
    smoke = golden_smoke
    evidence = smoke.recovered
    if gap == "no_rows":
        evidence.rows.clear()
    elif gap == "missing_row":
        del evidence.rows[1]
    elif gap == "teardown":
        evidence.teardown = None
    elif gap == "host":
        evidence.teardown["host_closed"] = False
    elif gap == "launch":
        evidence.rows[0]["_nhx_launches"]["verifier"] = "unknown"
    elif gap == "usage":
        evidence.rows[1]["response"]["usage"] = {"total_tokens": 1}
    elif gap == "rerun":
        smoke.attempt.seq = 1
    else:
        smoke.parent.spec["target"]["model_type"] = "openai_model"
    with pytest.raises(ValueError):
        smoke.run()
    smoke.submit.assert_called_once()


def test_golden_report_check_never_submits_or_cancels(golden_smoke, tmp_path):
    import json

    report = tmp_path / "report.json"
    saved = dict(
        workspace="deepswe-e2e",
        run_id="smoke",
        verdict="complete",
        expected=3,
        conclusive=3,
        solved=3,
        job_id="job",
        attempt_id="attempt",
    )
    report.write_text(json.dumps(saved))
    assert golden_smoke.run(report=report)["solved"] == 3
    report.write_text(json.dumps(saved | {"attempt_id": "other"}))
    with pytest.raises(ValueError, match="identity changed"):
        golden_smoke.run(report=report)
    golden_smoke.files.create_fileset.assert_not_called()
    golden_smoke.submit.assert_not_called()
    golden_smoke.jobs.cancel_job.assert_not_called()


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


def test_live_package_is_distinct_and_installed_only_after_verification(tmp_path, package, monkeypatch):
    import yaml
    from sandboxed_gym.runtime import codex_runtime as rt
    from sandboxed_gym.runtime import gym_host_runtime as host

    source = tmp_path / "source"
    root = tmp_path / "live"
    runtime = tmp_path / "codex"
    for name in rt.FILES:
        item = runtime / name
        item.parent.mkdir(parents=True, exist_ok=True)
        item.write_bytes(b"binary")
    (runtime / rt.LINK).symlink_to(rt.TARGET)
    args = (root, source, source, ("a",), 1, ds.DeadlineBudget(), tmp_path / ds.WHEEL_NAME)
    with pytest.raises(ValueError, match="pinned"):
        ds.package_environment(*args, runtime=runtime)
    monkeypatch.setattr(ds, "RUNTIME_PIN", ds.runtime_digest(runtime))
    root = tmp_path / "live2"
    ds.package_environment(root, *args[1:], runtime=runtime)
    files = ds.inventory(root)
    ds.verify(root, files, ("a",))
    assert rt.ARCHIVE in files and not any("golden" in f for f in files)
    config = yaml.safe_load((root / ds.LIVE_CONFIG).read_text())
    agent = config["deepswe_codex_agent"]["responses_api_agents"]["codex_agent"]
    relay = config["deepswe_codex_environment_server"]["environment_servers"]["single_agent_turn_legacy"]
    assert agent["concurrency"] == relay["max_concurrent_episodes"] == 1
    assert agent["codex_version"] == "0.144.4" and agent["reasoning_effort"] == "xhigh"
    assert agent["resources_server"] == relay["resources_server"]
    assert agent["timeout"] == 5400 and agent["session_close_timeout_seconds"] == 60
    resources = yaml.safe_load((root / ds.SERVER_CONFIG).read_text())["deepswe_codex_resources_server"][
        "resources_servers"
    ]["deepswe"]
    assert not resources["enforce_agent_no_network"] and "sandbox_model_server" not in resources
    assert agent["model_server"]["name"] == "policy_model" and resources["sandbox_provider"] == "sandbox"
    assert not resources["is_verifying_golden_patch"] and resources["allowed_agents"] == ["codex_agent"]
    assert resources["outcome_policy"]["by_stage"]["verification"]["by_failure_kind"]["deepswe:test_deadline"] == "fail"
    monkeypatch.setenv("NHX_WORK_PATH", str(tmp_path))
    monkeypatch.setenv("DEEPSWE_CODEX_RUNTIME", str(tmp_path / "runtime"))
    loaded = host.load_environment_package(root)
    with pytest.raises(ValueError):
        host._verify_staged_package(loaded, "0" * 64)
    assert not (tmp_path / "runtime").exists()
    host._verify_staged_package(loaded, ds.digest(files))
    assert (tmp_path / "runtime/node/bin/node").read_bytes() == b"binary"
