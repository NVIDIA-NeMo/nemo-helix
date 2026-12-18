# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Exercise the worker and recovery reader across the registered-result boundary."""

import asyncio
import json
from pathlib import Path
from unittest.mock import Mock

import httpx
import pytest
from nemo_evals.jobs.gym_checkpoints import CheckpointWriter, download_result, read_checkpoints
from nemo_helix_plugin.client.errors import NemoTransportError
from nemo_helix_plugin.jobs.client import JobsClient
from nemo_helix_plugin.jobs.schemas import HelixJobResultResponse
from nhx_evals_sdk.agent_eval.runtimes.gym import GymRewardMetric, discover_gym_tasks

POD = "00000000-0000-4000-8000-000000000001"
SIBLING = "00000000-0000-4000-8000-000000000002"


def row(index, **kwargs):
    identity = {"_ng_task_index": index, "_ng_rollout_index": 0, "_ng_rollout_id": f"r-{index}"}
    return {**identity, "_nhx_collector_record": identity, "response": "answer", "reward": index % 2, **kwargs}


class Store:
    def __init__(self, tmp_path, size=3):
        dataset = tmp_path / "tasks.jsonl"
        dataset.write_text(
            "".join(json.dumps({"responses_create_params": {"input": f"q{i}"}}) + "\n" for i in range(size))
        )
        self.tasks = discover_gym_tasks(dataset, metrics=[GymRewardMetric()])
        self.files = {}
        self.calls = []

    def save(self, name: str, path: Path):
        self.calls.append(name)
        self.files[name] = path.read_bytes()

    def writer(self, pod=POD, save=None):
        return CheckpointWriter(
            save=save or self.save, job_id="uid", attempt_id="attempt", pod_uid=pod, run_id="run", tasks=self.tasks
        )

    def read(self):
        client = Mock(spec=JobsClient)
        client.list_job_results.return_value.data.return_value.data = [
            HelixJobResultResponse(
                name=name,
                job="job",
                workspace="ws",
                attempt_id="attempt",
                artifact_url="ws/output#" + name,
                artifact_storage_type="fileset",
            )
            for name in self.files
        ]
        client.download_job_result.side_effect = lambda **kw: Mock(read=lambda: self.files[kw["name"]])
        result = read_checkpoints(client, workspace="ws", job_id="uid", attempt_id="attempt", tasks=self.tasks)
        client.list_job_results.assert_called_once_with(
            workspace="ws", name="uid", query_params={"attempt_id": "attempt"}
        )
        return result


@pytest.mark.parametrize(("size", "gap"), [(3, 1), (113, 34)])
async def test_reverse_completion_and_gap_preserve_original_ids_and_scores(tmp_path, size, gap):
    store = Store(tmp_path, size)
    writer = store.writer()
    for i in reversed(range(size)):
        if i != gap:
            result = row(i)
            await writer([row(i)], [result])
            result.clear()
    recovered = store.read()
    assert recovered.run_id == "run"
    assert recovered.missing == [store.tasks[gap].id]
    result = await recovered.score(store.tasks, tmp_path)
    assert result is not None and result.run_id == "run"
    assert {score.task_id: score.outputs[0].value for score in result.scores} == {
        task.id: i % 2 for i, task in enumerate(store.tasks) if i != gap
    }
    trials = result.trials
    assert [(t.task_id, t.metadata["reward"], t.metadata["gym_run_id"]) for t in trials] == [
        (task.id, i % 2, "run") for i, task in enumerate(store.tasks) if i != gap
    ]


@pytest.mark.parametrize("wrong", [[], [{}], [row(2)], [row(0), row(0)], [row(0, _ng_rollout_index=1)], [row(False)]])
async def test_invalid_identity_persists_failure_even_without_teardown(tmp_path, wrong):
    store = Store(tmp_path)
    writer = store.writer()
    with pytest.raises(ValueError, match="identity"):
        await writer([row(0)], wrong)
    assert store.calls == [f"validation-failed-{POD}"]
    with pytest.raises(ValueError, match="validation"):
        store.read()


async def test_concurrent_duplicate_reserves_before_upload_and_marks_once(tmp_path):
    store = Store(tmp_path)
    writer = store.writer()
    results = await asyncio.gather(*(writer([row(1)], [row(1)]) for _ in range(3)), return_exceptions=True)
    assert sum(isinstance(result, ValueError) for result in results) == 2
    assert sorted(store.calls) == [f"checkpoint-1-{POD}", f"validation-failed-{POD}"]
    with pytest.raises(ValueError, match="validation"):
        store.read()


async def test_lost_reply_cannot_free_reservation(tmp_path):
    store = Store(tmp_path)
    save = store.save

    def dropped(name, path):
        save(name, path)
        if name.startswith("checkpoint"):
            raise RuntimeError("lost reply")

    writer = store.writer(save=dropped)
    with pytest.raises(RuntimeError, match="lost"):
        await writer([row(0)], [row(0)])
    with pytest.raises(ValueError, match="duplicate"):
        await writer([row(0)], [row(0, reward=1)])
    assert json.loads(store.files[f"checkpoint-0-{POD}"])["row"]["reward"] == 0
    assert len(store.calls) == 2


async def test_reader_rejects_multiple_writers_and_unreadable_data(tmp_path):
    store = Store(tmp_path)
    await store.writer()([row(0)], [row(0)])
    await store.writer(SIBLING)([row(1)], [row(1)])
    with pytest.raises(ValueError, match="writers"):
        store.read()
    del store.files[f"checkpoint-1-{SIBLING}"]
    store.files[f"checkpoint-0-{POD}"] = b"bad"
    with pytest.raises(ValueError, match="checkpoint"):
        store.read()


@pytest.mark.parametrize("reward", [0, 1])
@pytest.mark.parametrize("cause", ["absent", "omitted", "scored_despite_failure"])
async def test_unproven_scores_never_survive_recovery(tmp_path, reward, cause):
    store = Store(tmp_path)
    writer = store.writer()
    result = row(0, reward=reward)
    if cause == "absent":
        result.pop("_nhx_collector_record")
    elif cause == "omitted":
        result["_nhx_collector_record"]["_ng_failure_events_omitted"] = True
    else:
        result["_nhx_collector_record"]["_ng_failure_events"] = [
            {"boundary": "collection", "operation": cause, "failure_kind": "transport_peer_drop"}
        ]
    await writer([row(0)], [result])
    await writer([row(1)], [row(1)])
    trials = store.read().trials(store.tasks, tmp_path)
    assert [(t.task_id, t.metadata["reward"]) for t in trials if t.metadata.get("reward") is not None] == [
        (store.tasks[1].id, 1)
    ]


async def test_reader_refuses_reordered_task_list_after_recovery(tmp_path):
    store = Store(tmp_path)
    await store.writer()([row(0)], [row(0)])
    recovered = store.read()
    with pytest.raises(ValueError, match="task"):
        recovered.trials(list(reversed(store.tasks)), tmp_path)


@pytest.mark.parametrize(
    "bad",
    [
        {"_nhx_collector_record": {"_ng_task_index": 0, "_ng_rollout_index": 0, "_ng_rollout_id": "foreign"}},
        {"_ng_rollout_id": []},
        {"_nhx_collector_record": [row(0), row(0)]},
    ],
)
async def test_conflicting_collector_evidence_registers_before_upload(tmp_path, bad):
    store = Store(tmp_path)
    with pytest.raises(ValueError, match="identity"):
        await store.writer()([row(0)], [row(0, **bad)])
    assert store.calls == [f"validation-failed-{POD}"]


async def test_duplicate_launch_failure_is_durable(tmp_path):
    store = Store(tmp_path)
    writer = store.writer()
    with pytest.raises(ValueError, match="duplicate launch"):
        await writer.duplicate_launch(0)
    assert json.loads(store.files[f"validation-failed-{POD}"])["cause"] == "duplicate launch"
    with pytest.raises(ValueError, match="validation"):
        store.read()


@pytest.mark.parametrize("duplicate", ["stage-environment", "agent-evaluate", None])
async def test_step_pod_identity_includes_failed_siblings(tmp_path, duplicate):
    from types import SimpleNamespace

    store = Store(tmp_path)
    await store.writer()([row(0)], [row(0)])
    records = {
        step: [SimpleNamespace(name=f"task-{uid}", status="running")]
        for step, uid in (("stage-environment", SIBLING), ("agent-evaluate", POD))
    }
    if duplicate:
        records[duplicate].append(SimpleNamespace(name=f"task-{SIBLING}", status="failed"))
        with pytest.raises(ValueError, match="one Pod"):
            store.read().check_step_pods(records)
    else:
        assert store.read().check_step_pods(records) == POD
        records["agent-evaluate"][0].name = f"task-{SIBLING}"
        with pytest.raises(ValueError, match="writer"):
            store.read().check_step_pods(records)


@pytest.mark.parametrize("size,slots", [(4, 3), (113, 8)])
async def test_refill_across_checkpoint_projection(tmp_path, monkeypatch, size, slots):
    from sandboxed_gym import SandboxedGymServeConfig
    from sandboxed_gym.orchestrator import SandboxedGymSession

    store = Store(tmp_path, size)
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

    def post(chunk):
        record = row(chunk[0]["_ng_task_index"])
        record["_nhx_collector_record"]["reward"] = record["reward"]
        return [record]

    monkeypatch.setattr(session, "_post_chunk", post)
    results = await session.arun_rollouts([row(i) for i in range(size)], checkpoint=store.writer())
    assert len(store.files) == len(results) == size
    assert all("_nhx_collector_record" not in item for item in results)
    assert set(store.read().rows) == set(range(size))


async def test_host_identity_error_registers_failure_before_worker_exit(tmp_path, monkeypatch):
    import concurrent.futures
    import time

    from sandboxed_gym import SandboxedGymServeConfig
    from sandboxed_gym.orchestrator import SandboxedGymSession
    from sandboxed_gym.runtime.gym_host_runtime import Handler
    from sandboxed_gym.runtime.rollout_evidence import RolloutEvidence

    monkeypatch.setenv("NHX_WORK_PATH", str(tmp_path))
    RolloutEvidence([row(0)])
    future = concurrent.futures.Future()
    with pytest.raises(ValueError) as err:
        RolloutEvidence([row(0)])
    future.set_exception(err.value)
    handler = Handler.__new__(Handler)
    payload = handler._await_results(future, time.monotonic())
    assert json.loads(payload)["error"]["code"] == "invalid_rollout_evidence"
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
                rollout_max_in_flight=1,
                rollout_admission_window_s=160,
            ),
        )
    )
    session = SandboxedGymSession(cfg=cfg, broker_server=Mock(), broker=Mock(), host_provider=Mock(), host=Mock())
    monkeypatch.setattr(session, "_post_chunk", lambda _: session._decode_results(payload))
    store = Store(tmp_path)
    with pytest.raises(ValueError):
        await session.arun_rollouts([row(0)], checkpoint=store.writer())
    assert store.calls == [f"validation-failed-{POD}"]


@pytest.mark.parametrize(
    "event", [{}, {"operation": "scored_despite_failure"}, {"boundary": "invalid", "failure_kind": "x"}]
)
def test_malformed_collector_event_cannot_score(event):
    from nemo_evals.jobs.gym_checkpoints import _for_scoring
    from sandboxed_gym.runtime.rollout_evidence import RolloutEvidence

    merged = {"reward": 1, "_ng_failure_events": [event]}
    result = _for_scoring({"reward": 1, "_nhx_collector_record": merged})
    assert "reward" not in result
    evidence = RolloutEvidence.__new__(RolloutEvidence)
    evidence.record = merged
    evidence.identity = {}
    result = {"reward": 1}
    evidence.attach({}, result)
    assert result["_ng_failure_class"] == "unconfirmed_collection"


@pytest.mark.parametrize("name", [f"checkpoint-1-{POD}", "agent-eval-results"])
def test_interrupted_download_restarts_only_the_same_get(name):
    client = Mock(spec=JobsClient)
    reader = client.with_options.return_value
    read = reader.download_job_result.return_value.read
    lost = NemoTransportError(httpx.ReadError("interrupted"))
    read.side_effect = [lost, b"complete"]
    options = dict(workspace="ws", job_id="uid", name=name)
    assert download_result(client, **options, remaining=Mock(side_effect=[21, 7])) == b"complete"
    assert [c.kwargs for c in client.with_options.call_args_list] == [{"timeout": 21}, {"timeout": 7}]
    assert [c.kwargs for c in reader.download_job_result.call_args_list] == [
        dict(workspace="ws", job="uid", name=name)
    ] * 2


@pytest.mark.parametrize("scenario", ["expired", "second_disconnect", "invalid", "no_deadline"])
def test_download_never_loops_or_retries_invalid_results(scenario):
    client = Mock(spec=JobsClient)
    client.with_options.return_value = client
    error = ValueError if scenario == "invalid" else NemoTransportError
    read = client.download_job_result.return_value.read
    read.side_effect = error(httpx.ReadError("interrupted"))
    remaining = Mock(side_effect=[10, TimeoutError() if scenario == "expired" else 5])
    with pytest.raises(TimeoutError if scenario == "expired" else error):
        download_result(
            client,
            workspace="ws",
            job_id="uid",
            name="agent-eval-results",
            remaining=None if scenario == "no_deadline" else remaining,
        )
    assert read.call_count == (2 if scenario == "second_disconnect" else 1)
