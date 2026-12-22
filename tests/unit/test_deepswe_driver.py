# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Adversarial timing, claim and reporting fixtures."""

import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "plugins/nemo-evals/examples"))
from deepswe_gym import driver as d  # noqa: E402


class Clock:
    def __init__(self, t=0):
        self.t = t

    def now(self):
        return self.t

    def sleep(self, s):
        self.t += s


def timing(**kwargs):
    return d.Timing.create(
        **(
            {
                "slot_at": 0,
                "started_at": 10,
                "claim_time": 110,
                "startup_s": 120,
                "clock_skew_s": 30,
                "termination_grace_s": 30,
                "preclaim_s": 600,
                "driver_termination_allowance_s": 300,
                "recovery_s": 3600,
            }
            | kwargs
        )
    )


def test_deadlines_use_original_attempt_and_driver_start():
    t = timing()
    assert t.start_not_after == 230 and t.latest_start_at == 260
    assert t.deadline_at == 260 + 10860 + 30
    assert t.release_not_before == t.deadline_at + 11340
    assert t.driver_active_s == 600 + t.release_not_before - 110 + 600
    assert t.terminal_by == 10 + t.driver_active_s + 300
    assert t.pytest_timeout_s >= t.terminal_by / 0.8
    timing(recovery_s=72 * 3600 - t.terminal_by)
    with pytest.raises(ValueError):
        timing(recovery_s=72 * 3600 - t.terminal_by + 1)
    with pytest.raises(ValueError):
        timing(claim_time=611)


def job(**kwargs):
    return SimpleNamespace(
        **(
            {
                "workspace": "deepswe-e2e",
                "name": "deepswe-run",
                "id": "id",
                "attempt_id": "attempt",
                "custom_fields": {"deepswe_run": "run"},
                "status": "active",
            }
            | kwargs
        )
    )


def step(name="agent-evaluate", status="completed"):
    return SimpleNamespace(name=name, status=status, attempt_id="attempt", job_id="id")


@pytest.mark.parametrize("report_only", [True, False])
def test_unknown_submission_gets_fresh_final_read_without_reposting(report_only):
    clock = Clock(110)
    reads = []

    def get(key, timeout):
        reads.append((clock.now(), key))
        return job(status="completed") if clock.now() > 260 else None

    submit = Mock(side_effect=ConnectionResetError)
    run = d.Run("run", timing(), get, Mock(), clock=clock.now, sleep=clock.sleep)
    result = run.resolve(None if report_only else submit)
    assert result.id == "id" and reads[-1][0] > 260
    assert submit.call_count == int(not report_only)
    clock.t = 400
    assert run.resolve(None).id == "id" and len(reads) == 8


def test_cutoff_and_conflicting_parent_never_permit_replay():
    clock = Clock(230)
    submit = Mock()
    run = d.Run("run", timing(), lambda *_: job(name="other"), Mock(), clock=clock.now, sleep=clock.sleep)
    with pytest.raises(d.NotSubmitted):
        run.resolve(submit)
    submit.assert_not_called()
    with pytest.raises(ValueError):
        run.resolve(None)


@pytest.mark.parametrize("scenario", ["pending", "caught_up", "stuck", "absent"])
def test_observe_transition_twice_under_one_deadline(scenario):
    clock = Clock(260)
    calls = []

    def read(key, timeout):
        calls.append(clock.now())
        if scenario in {"caught_up", "pending"} and len(calls) >= 2:
            return job(status="completed")
        return job()

    def steps(*args):
        items = [step("stage-environment")]
        if scenario != "absent":
            items.append(step(status="pending" if scenario == "pending" else "completed"))
        return items

    run = d.Run("run", timing(), read, steps, clock=clock.now, sleep=clock.sleep)
    parent = run.resolve(None)
    if scenario in {"absent", "stuck"}:
        with pytest.raises(d.TransitionError):
            run.wait(parent)
    else:
        assert run.wait(parent).status == "completed"
    assert calls[-1] > 260 and all(t <= timing().deadline_at for t in calls)


def test_late_terminal_reply_does_not_count():
    clock = Clock(260)

    def late(*_):
        clock.sleep(timing().deadline_at)
        return job(status="completed")

    run = d.Run("run", timing(), late, Mock(), clock=clock.now, sleep=clock.sleep)
    with pytest.raises(TimeoutError):
        run.resolve(None)


@pytest.mark.parametrize(
    "covered,weekly,failed,expected",
    [
        (113, False, False, "complete"),
        (112, False, False, "failed"),
        (91, True, False, "partial"),
        (90, True, False, "failed"),
        (113, True, True, "failed"),
    ],
)
def test_verdict(covered, weekly, failed, expected):
    assert d.verdict(covered, 113, weekly=weekly, failed=failed, min_partial_coverage=0.8) == expected


@pytest.mark.parametrize(
    "overrides",
    [
        {"reward": True},
        {"mask_sample": True},
        {"verification_attempts": True},
        {"replayed_saved_patch": True},
        {"inconclusive_attempts": 1},
        {"_nhx_collector_record": {"reward": True}},
        {"_nhx_collector_record": {"reward": 1, "mask_sample": True}},
        {"_nhx_collector_record": {"reward": 1, "evaluation_completed": False}},
        {"_nhx_collector_record": {"reward": 1, "verification_attempts": 2}},
        {"evaluation_completed": False},
        {"verification_attempts": 2},
        {"verifier_timeout_s": 1800},
        {"response": {"status": "incomplete"}},
        {"agent_error": "failed"},
        {"_ng_failure_record": {"delivery": "possibly_delivered"}},
        {"_nhx_collector_record": None},
        {"_nhx_collector_record": {"_ng_failure_events_omitted": True}},
    ],
)
def test_masked_rewards_never_score(overrides):
    row = {
        "reward": 1,
        "verification_attempts": 1,
        "evaluation_completed": True,
        "response": {"status": "completed"},
        "_nhx_collector_record": {"reward": 1},
        "_nhx_launches": {"agent": "confirmed", "verifier": "confirmed"},
    }
    assert d.reward(row, live=True) == 1
    assert d.reward(row | overrides, live=True) is None


def test_claims_expiry_duplicate_and_conditional_finish():
    from deepswe_gym.claims import Claims, scheduled_run_id
    from kubernetes.client.exceptions import ApiException

    store = {}

    class Api:
        def read_namespaced_config_map(self, name, namespace):
            if name not in store:
                raise ApiException(404)
            return store[name]

        def create_namespaced_config_map(self, namespace, body):
            name = body["metadata"]["name"]
            if name in store:
                raise ApiException(409)
            store[name] = SimpleNamespace(metadata=SimpleNamespace(uid="uid-" + name), data=body["data"])
            return store[name]

        def patch_namespaced_config_map(self, name, namespace, body, **kwargs):
            record = store[name]
            assert body[0]["value"] == record.metadata.uid
            assert body[1]["value"] == record.data["run_id"]
            record.data["state"] = "finished"

        def delete_namespaced_config_map(self, name, namespace, body):
            assert body["preconditions"]["uid"] == store[name].metadata.uid
            del store[name]

    clock = Clock(110)
    claims = Claims(Api(), "example-dev", clock.now)
    args = dict(run_id="run", owner="driver", owner_uid="uid", expiry=220, timing=timing(), live=True, report="reports")
    lease = claims.acquire(**args)
    with pytest.raises(RuntimeError):
        claims.acquire(**args)
    claims.finish(lease)
    with pytest.raises(RuntimeError):
        claims.acquire(**args)
    clock.t = 220
    with pytest.raises(ValueError):
        claims.acquire(**args)
    clock.t = timing().release_not_before
    next_run = claims.acquire(
        **(
            args
            | dict(
                run_id="next",
                expiry=clock.t + 30,
                timing=timing(slot_at=clock.t, started_at=clock.t, claim_time=clock.t),
            )
        )
    )
    assert next_run.data["run_id"] == "next"
    assert scheduled_run_id("example-dev", "17 7 * * 0", "2026-12-13T07:17:00Z") == scheduled_run_id(
        "example-dev", "17 7 * * 0", "2026-12-13T07:17:00+00:00"
    )


def test_owner_recovery_refuses_replaced_or_running_job():
    from deepswe_gym.claims import validate_owner

    meta = SimpleNamespace(uid="uid", name="driver")
    obj = SimpleNamespace(metadata=meta, status=SimpleNamespace(conditions=[]))
    validate_owner(obj, "driver", "uid", recovery=False)
    with pytest.raises(ValueError):
        validate_owner(obj, "driver", "uid", recovery=True)
    obj.status.conditions = [SimpleNamespace(type="Failed", status="True")]
    validate_owner(obj, "driver", "uid", recovery=True)
    with pytest.raises(ValueError):
        validate_owner(obj, "driver", "new", recovery=True)


def test_dedicated_workspace_and_request_lifetime():
    from deepswe_gym import submit

    client = Mock()
    client.require_workspace.return_value = "default"
    with pytest.raises(ValueError, match="workspace"):
        submit.golden_request("default", "profile", "id", "env", "suite", "a" * 64, 3)
    request = submit.golden_request(
        d.WORKSPACE, "profile", "id", "env", "suite", "a" * 64, 3, start_not_after=230, output_location="reports"
    )
    assert request.spec["target"]["start_not_after"] == "1970-01-01T00:03:50Z"
    assert request.output_location == "reports"
    with pytest.raises(ValueError, match="workspace"):
        submit.submit_once(client, d.WORKSPACE, request)
    with pytest.raises(ValueError, match="workspace"):
        submit.publish(client, d.WORKSPACE, Path("absent"), "")
    with pytest.raises(ValueError, match="workspace"):
        d.Run.from_client(client, "id", timing())


def test_recover_uses_stored_bounds_and_original_owner():
    from dataclasses import asdict

    from deepswe_gym.claims import Claims

    api = Mock()
    batch = Mock()
    data = {k: str(v) for k, v in asdict(timing()).items()} | dict(
        run_id="run",
        mode="live",
        state="held",
        owner="driver",
        owner_uid="uid",
        workspace=d.WORKSPACE,
        deployment="example-dev",
        job="deepswe-run",
    )
    marker = SimpleNamespace(data=data)
    api.read_namespaced_config_map.return_value = marker
    batch.read_namespaced_job.return_value = SimpleNamespace(
        metadata=SimpleNamespace(name="driver", uid="uid"),
        status=SimpleNamespace(conditions=[SimpleNamespace(type="Complete", status="True")]),
    )
    claims = Claims(api, "example-dev", Clock(99999).now)
    assert claims.recover("run", batch) == (marker, timing())
    api.create_namespaced_config_map.assert_not_called()
    api.read_namespaced_config_map.assert_called_once_with("deepswe-live", "example-dev")
    api.read_namespaced_config_map.side_effect = [SimpleNamespace(data=data | dict(run_id="other"))]
    with pytest.raises(ValueError):
        claims.recover("run", batch)


@pytest.mark.asyncio
@pytest.mark.parametrize("live", [True, False])
async def test_launches_require_dispatch_and_return_for_the_right_task(live):
    from nemo_evals.jobs.gym_launches import Launches

    task = SimpleNamespace(metadata={"gym_row_extras": {"image": "approved"}})
    launches = Launches([task], live=live)
    evidence = {}
    if live:
        assert await launches.reserve("a", "approved") == "agent"
        cmd = "bash /tmp/process_supervisor.sh -- bash /tmp/harness_runner.sh /tmp/params.sh"
        await launches.exec_started("a", cmd)
        launches.exec_returned("a", cmd)
        launches.closed("a")
        evidence["agent"] = "confirmed"
    assert await launches.reserve("v", "approved") == "verifier"
    cmd = "timeout --verbose --kill-after=30 1800 bash /tests/test.sh"
    await launches.exec_started("v", "chmod 0755 /tests/test.sh")
    await launches.exec_started("v", cmd)
    assert launches.snapshot(0) == evidence | {"verifier": "unknown"}
    launches.exec_returned("v", cmd)
    launches.closed("v")
    result = [{"_ng_task_index": 0}]
    launches.attach(result)
    assert result[0]["_nhx_launches"] == evidence | {"verifier": "confirmed"}
    assert launches.all_closed()
    with pytest.raises(ValueError, match="duplicate"):
        await launches.reserve("again", "approved")
    with pytest.raises(ValueError, match="duplicate"):
        launches.attach(result)
    with pytest.raises(ValueError):
        Launches([task, task], live=live)


def test_two_fresh_absences_needed_and_caught_up_successor_wins():
    clock = Clock(261)
    parents = iter([job(), job(), job(status="completed")])
    snapshots = iter([[step("stage-environment")], [step(status="active")]])
    run = d.Run(
        "run", timing(), lambda *_: next(parents), lambda *_: next(snapshots), clock=clock.now, sleep=clock.sleep
    )
    assert run.wait(run.resolve()).status == "completed"
    assert clock.now() == 321


def test_summary_joins_private_evidence_and_sdk_without_copying_raw_data():
    from deepswe_gym.reconcile import summary

    row = {
        "_nhx_launches": {"verifier": "confirmed"},
        "_nhx_episode_ids": {"verifier": "private"},
        "reward": 1,
        "response": {"output": []},
        "evaluation_completed": True,
        "verification_attempts": 1,
        "_nhx_collector_record": {"reward": 1},
        "prompt": "do not publish",
    }
    out = summary(["task-a", "task-b"], {0: row}, {"task-a": 1}, live=False)
    assert out["solved"] == 1 and out["conclusive"] == 1 and out["expected"] == 2
    assert out["verdict"] == "failed" and "do not publish" not in str(out) and "private" not in str(out)
    with pytest.raises(ValueError):
        summary(["task-a", "task-b"], {0: row, 1: row}, {"task-a": 1, "task-b": 1}, live=False)
    with pytest.raises(ValueError):
        summary(["task-a"], {0: row}, {"task-a": 0}, live=False)


def test_driver_validates_owner_metadata_and_active_deadline_before_claiming():
    import datetime as dt

    from e2e.deepswe import manual_timing, owner_timing

    owner = SimpleNamespace(
        metadata=SimpleNamespace(name="driver", uid="uid", owner_references=[]),
        status=SimpleNamespace(conditions=[], start_time=dt.datetime.fromtimestamp(100, dt.UTC)),
        spec=SimpleNamespace(active_deadline_seconds=manual_timing(100, 100, 100).driver_active_s),
    )
    batch = Mock()
    batch.read_namespaced_job.return_value = owner
    env = dict(
        DRIVER_JOB_NAME="driver", DRIVER_JOB_UID="uid", NHX_WORKSPACE=d.WORKSPACE, DRIVER_NAMESPACE="test-namespace"
    )
    assert owner_timing(env, batch, 99, 101) == manual_timing(99, 100, 101)
    for key in env:
        with pytest.raises(ValueError):
            owner_timing(env | {key: ""}, batch, 99, 101)
    owner.spec.active_deadline_seconds += 1
    with pytest.raises(ValueError):
        owner_timing(env, batch, 99, 101)


@pytest.mark.parametrize("bad_score", [True, "1"])
def test_report_rejects_non_numeric_sdk_rewards(bad_score):
    from deepswe_gym.reconcile import _scores

    trial = dict(task_id="a", id="t", status="completed")
    score = dict(
        task_id="a",
        trial_id="t",
        status="completed",
        metric_type="gym_reward",
        outputs=[dict(name="reward", value=bad_score)],
    )
    with pytest.raises(ValueError):
        _scores([trial], [score])


def test_terminal_evidence_must_agree_with_the_episode_count():
    from deepswe_gym.reconcile import check_cleanup

    terminal = dict(episodes_closed=True, host_closed=True, episode_counts={"agent": 0, "verifier": 3})
    assert check_cleanup(terminal, 3, live=False)
    assert not check_cleanup(None, 3, live=False)
    assert not check_cleanup(terminal | {"episodes_closed": False}, 3, live=False)
    with pytest.raises(ValueError):
        check_cleanup(terminal, 3, live=True)


@pytest.mark.parametrize("failed", [True, False])
def test_driver_prints_only_the_public_report(failed, capsys):
    import json
    import logging

    from e2e.deepswe import report_action

    sentinel = "private-patch-and-key"

    def action():
        print(sentinel)
        print(sentinel, file=sys.stderr)
        logging.error(sentinel)
        if failed:
            raise ValueError(sentinel)
        return {"verdict": "complete", "tasks": [sentinel], "unknown": sentinel, "solved": 3}

    assert report_action(action) == int(failed)
    output = capsys.readouterr()
    assert not output.err and sentinel not in output.out
    assert json.loads(output.out) == (
        {"verdict": "failed", "cause": "invalid_evidence"} if failed else {"verdict": "complete", "solved": 3}
    )


def test_late_recovery_allows_inspection_but_never_more_work():
    t = timing()
    clock = Clock(t.report_by + 1)
    job = SimpleNamespace(
        workspace=d.WORKSPACE,
        name="deepswe-run",
        id="original",
        attempt_id="attempt",
        custom_fields={"deepswe_run": "run"},
        status="active",
    )
    run = d.Run("run", t, lambda *_: job, Mock(), clock=clock.now, sleep=clock.sleep, observe_until=t.report_by)
    assert run.resolve() is job
    with pytest.raises(TimeoutError):
        run.wait(job)
    run.steps.assert_not_called()
    assert run.times == t


def test_execute_recovers_terminal_steps_without_cancellation(monkeypatch, tmp_path):
    from e2e import deepswe as wrapper

    clock = Clock(150)
    run = d.Run(
        "run",
        timing(),
        lambda *_: job(),
        lambda *_: [step("stage-environment"), step()],
        clock=clock.now,
        sleep=clock.sleep,
    )
    monkeypatch.setattr(wrapper, "JobsClient", Mock())
    monkeypatch.setattr(run, "cancel", Mock(side_effect=AssertionError("no running step to cancel")))
    monkeypatch.setenv("DRIVER_NAMESPACE", "test")
    monkeypatch.setattr(
        wrapper,
        "reconcile",
        Mock(
            return_value=(
                dict(conclusive=3, verdict="complete"),
                dict(host_closed=True, episodes_closed=True, episode_counts={"agent": 0, "verifier": 3}),
            )
        ),
    )
    result = wrapper.execute(Mock(), run, [1, 2, 3], None, tmp_path / "private")
    assert result["cause"] == "platform_transition_stuck" and result["verdict"] == "complete"
    assert result["episode_counts"] == {"agent": 0, "verifier": 3}
    assert result["host_closed"] is True and result["episodes_closed"] is True
    assert result["submission"] == "observed"
    assert run.attempt_id == "attempt"


def test_recovery_keeps_original_identity_after_rerun(tmp_path):
    import json

    from e2e.deepswe import original_identity

    report = tmp_path / "report"
    expected = dict(workspace=d.WORKSPACE, deployment="test", run_id="run")
    assert original_identity(report, expected) == {}
    report.write_text(json.dumps(expected | dict(job_id="id", attempt_id="first")))
    ids = original_identity(report, expected)
    run = d.Run("run", timing(), lambda *_: job(attempt_id="rerun"), Mock(), clock=Clock(150).now, **ids)
    with pytest.raises(ValueError, match="identity"):
        run.resolve()
    with pytest.raises(ValueError, match="identity"):
        original_identity(report, expected | dict(run_id="another"))


def test_staging_failure_preserves_missing_results_and_cleanup_deadline(monkeypatch, tmp_path):
    from e2e import deepswe as wrapper

    clock = Clock(150)
    run = d.Run(
        "run",
        timing(),
        lambda *_: job(status="error"),
        lambda *_: [step("stage-environment", "error")],
        observe_until=timing().report_by,
        clock=clock.now,
        sleep=clock.sleep,
    )
    monkeypatch.setattr(wrapper, "JobsClient", Mock())
    monkeypatch.setenv("DRIVER_NAMESPACE", "test")
    monkeypatch.setattr(wrapper, "reconcile", Mock(side_effect=ValueError("sentinel")))
    result = wrapper.execute(Mock(), run, [SimpleNamespace(id=x) for x in ("a", "b", "c")], None, tmp_path / "private")
    assert result["verdict"] == "failed" and result["cause"] == "invalid_evidence" and result["missing"] == 3
    assert result["cleanup"] == "ttl" and clock.t >= timing().release_not_before
    assert "sentinel" not in (tmp_path / "private").read_text()


@pytest.mark.parametrize("reason", ["conflict", "expired", "unknown"])
def test_conditional_finish_on_known_no_work_only(reason):
    from deepswe_gym.claims import Claims
    from kubernetes.client.exceptions import ApiException

    clock = Clock(110)
    api = Mock()
    api.read_namespaced_config_map.side_effect = ApiException(404)

    def create(namespace, body):
        if body["metadata"]["name"] == "deepswe-live":
            if reason == "expired":
                clock.t = 231
            return SimpleNamespace(metadata=SimpleNamespace(uid="held"), data=body["data"])
        if reason == "unknown":
            raise TimeoutError
        raise ApiException(409)

    api.create_namespaced_config_map.side_effect = create
    with pytest.raises((RuntimeError, TimeoutError, ValueError)):
        Claims(api, "ns", clock.now).acquire(
            run_id="run", owner="driver", owner_uid="uid", expiry=220, timing=timing(), live=True, report="r"
        )
    if reason == "unknown":
        api.patch_namespaced_config_map.assert_not_called()
    else:
        patch = api.patch_namespaced_config_map.call_args.args[2]
        assert [op["value"] for op in patch] == ["held", "run", "finished"]
        assert all(op["path"] != "/data/release_not_before" for op in patch)


def test_preparation_failure_never_posts_or_waits_for_a_job(monkeypatch, tmp_path):
    from deepswe_gym import execution

    from e2e import deepswe as wrapper

    run = Mock(run_id="run", job_id=None, submitted=False)
    monkeypatch.setattr(wrapper, "JobsClient", Mock())
    monkeypatch.setenv("DRIVER_NAMESPACE", "fixture")
    prepare = Mock(side_effect=ValueError("sentinel"))
    monkeypatch.setattr(execution, "approved_refs", prepare)
    result = wrapper.execute(Mock(), run, [], Mock(), tmp_path / "r", approval_sha="a" * 64)
    prepare.assert_called_once()
    assert result["cause"] == "invalid_evidence" and result["verdict"] == "failed"
    assert result["submission"] == "not_submitted"
    run.resolve.assert_not_called()
    run.sleep.assert_not_called()
    assert "sentinel" not in (tmp_path / "r").read_text()


@pytest.mark.asyncio
@pytest.mark.parametrize("size, slots", [(3, 3), (113, 8)])
async def test_final_bundle_keeps_siblings_and_never_rescores(tmp_path, monkeypatch, size, slots):
    import io
    import json
    import tarfile
    from contextlib import contextmanager

    import httpx
    from deepswe_gym.reconcile import read_bundle, summary
    from nemo_evals.jobs.gym_rollouts import audit_row, scoring_rows
    from nemo_helix_plugin.client.errors import NemoTransportError
    from nhx_evals_sdk.agent_eval.evaluator import AgentEvaluator
    from nhx_evals_sdk.agent_eval.runtimes.gym import GymRewardMetric, discover_gym_tasks
    from nhx_evals_sdk.agent_eval.runtimes.gym.sandboxed import SandboxedGymAgentTaskRunner, SandboxedGymRuntimeConfig
    from nhx_evals_sdk.agent_eval.tasks import AgentEvalRunConfig
    from sandboxed_gym import SandboxedGymServeConfig
    from sandboxed_gym.orchestrator import RolloutTransportError, SandboxedGymSession

    dataset = tmp_path / "tasks.jsonl"
    dataset.write_text("".join(json.dumps({"responses_create_params": {"input": f"q{i}"}}) + "\n" for i in range(size)))
    tasks = discover_gym_tasks(dataset, metrics=[GymRewardMetric()])
    ids = [task.id for task in tasks]
    cfg = SandboxedGymServeConfig.model_validate(
        dict(
            job_id="job",
            sandbox=dict(
                image="runtime:dev",
                network_policy={"egress_allow": []},
                environment_pvc_claim="env",
                workspace_pvc_claim="work",
                rollout_chunk_size=1,
                rollout_max_attempts=1,
                rollout_max_in_flight=slots,
                rollout_admission_window_s=160,
            ),
        )
    )
    session = SandboxedGymSession(cfg=cfg, broker_server=Mock(), broker=Mock(), host_provider=Mock(), host=Mock())
    seen = []
    evidence = []

    def post(chunk):
        i = chunk[0]["_ng_task_index"]
        seen.append(i)
        if i == 1:
            raise RolloutTransportError("lost", retryable=False, origin="proxy")
        identity = dict(_ng_task_index=i, _ng_rollout_index=0, _ng_rollout_id=f"r{i}", reward=i % 2)
        return [
            dict(
                identity,
                _nhx_collector_record=identity,
                response={"status": "completed", "output": "answer"},
                verification_attempts=1,
                evaluation_completed=True,
            )
        ]

    monkeypatch.setattr(session, "_post_chunk", post)

    async def collect(examples):
        rows = await session.arun_rollouts(examples)
        for row in rows:
            i = row["_ng_task_index"]
            evidence.append(
                dict(
                    audit_row(row),
                    _nhx_launches={"agent": "confirmed", "verifier": "confirmed"},
                    _nhx_episode_ids={"agent": f"a{i}", "verifier": f"v{i}"},
                )
            )
        return scoring_rows(rows, size)

    runner = SandboxedGymAgentTaskRunner(
        config=SandboxedGymRuntimeConfig(rollout_url="http://test.invalid", agent_ref_name="simple_agent"),
        collect=collect,
    )
    work = tmp_path / "work"
    result = await AgentEvaluator().run(
        tasks=tasks, target=runner, config=AgentEvalRunConfig(run_id="run", work_dir=work)
    )
    assert sorted(seen) == list(range(size))
    pod = "00000000-0000-4000-8000-000000000002"
    audit = dict(
        task_ids=ids, job_id="job", attempt_id="attempt", run_id="run", pod_uid=pod, rows=evidence, teardown={}
    )
    (work / "gym-collection.json").write_text(json.dumps(audit))
    result.persist(work, write_dashboard=False)
    archive = io.BytesIO()
    with tarfile.open(fileobj=archive, mode="w:gz") as tar:
        tar.add(work, arcname="bundle")
    jobs = Mock()
    jobs.with_options.return_value = jobs
    run = SimpleNamespace(job_id="job", attempt_id="attempt", remaining=lambda: 30)
    records = {"agent-evaluate": [SimpleNamespace(name=f"task-{pod}")]}
    registration = SimpleNamespace(name="agent-eval-results", workspace=d.WORKSPACE, job="job", attempt_id="attempt")
    jobs.list_job_results.return_value.data.return_value.data = [registration]

    @contextmanager
    def stream():
        if jobs.download_job_result.call_count == 1:
            raise NemoTransportError(httpx.ReadError("interrupted"))
        yield iter([archive.getvalue()])

    jobs.download_job_result.return_value.stream = stream
    rows, scores, _ = read_bundle(jobs, run, ids, records)
    assert len(scores) == size - 1 and ids[1] not in scores
    assert jobs.download_job_result.call_count == 2
    report = summary(ids, rows, scores, live=True, weekly=size == 113)
    assert report["verdict"] == ("partial" if size == 113 else "failed")
    assert report["conclusive"] == size - 1 and report["tasks"][1]["reward"] is None
    registration.attempt_id = "other"
    with pytest.raises(ValueError, match="registration"):
        read_bundle(jobs, run, ids, records)
    assert jobs.download_job_result.call_count == 2
