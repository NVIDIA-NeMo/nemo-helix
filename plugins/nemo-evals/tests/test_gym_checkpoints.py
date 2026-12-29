# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Exercise the worker and recovery reader across the registered-result boundary."""

import asyncio
import json
from pathlib import Path
from unittest.mock import Mock

import pytest
from nemo_evals.jobs.gym_checkpoints import CheckpointWriter, read_checkpoints
from nemo_helix_plugin.jobs.client import JobsClient
from nemo_helix_plugin.jobs.schemas import HelixJobResultResponse
from nhx_evals_sdk.agent_eval.evaluator import AgentEvaluator
from nhx_evals_sdk.agent_eval.runtimes.gym import GymRewardMetric, discover_gym_tasks
from nhx_evals_sdk.agent_eval.runtimes.gym.sandboxed import SandboxedGymAgentTaskRunner, SandboxedGymRuntimeConfig
from nhx_evals_sdk.agent_eval.tasks import AgentEvalRunConfig

POD = "00000000-0000-4000-8000-000000000001"
SIBLING = "00000000-0000-4000-8000-000000000002"
UPLOAD = {"event_id": "a", "boundary": "sandbox", "failure_kind": "provider_io_timeout", "operation": "upload"}
RESEND = {
    "event_id": "b",
    "boundary": "collection",
    "failure_kind": "transport_peer_drop",
    "operation": "scored_despite_failure",
}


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

    def client(self):
        client = Mock(spec=JobsClient)
        client.list_job_results.return_value.data.return_value.data = [
            HelixJobResultResponse(
                name=name,
                job="uid",
                workspace="ws",
                attempt_id="attempt",
                artifact_url="ws/output#" + name,
                artifact_storage_type="fileset",
            )
            for name in self.files
        ]
        client.download_job_result.side_effect = lambda **kw: Mock(read=lambda: self.files[kw["name"]])
        return client

    def read(self):
        client = self.client()
        result = read_checkpoints(client, workspace="ws", job_id="uid", attempt_id="attempt", tasks=self.tasks)
        client.list_job_results.assert_called_once_with(
            workspace="ws", name="uid", query_params={"attempt_id": "attempt"}
        )
        return result

    async def live_score(self, tmp_path, reply):
        async def collect(examples):
            rows = [reply]
            await self.writer()(examples, rows)
            return rows

        runner = SandboxedGymAgentTaskRunner(
            config=SandboxedGymRuntimeConfig(rollout_url="http://host"), collect=collect
        )
        return await AgentEvaluator().run(
            tasks=self.tasks, target=runner, config=AgentEvalRunConfig(run_id="run", work_dir=tmp_path)
        )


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


@pytest.mark.parametrize(
    ("last", "error"),
    [
        ({"name": f"validation-failed-{POD}"}, "validation"),
        ({"name": f"checkpoint-1-{SIBLING}"}, "multiple checkpoint writers"),
        ({"name": "summary"}, "duplicate job result name"),
        ({"job": "other"}, "foreign"),
        ({"attempt_id": "other"}, "foreign"),
        ({"workspace": "other"}, "foreign"),
    ],
)
async def test_reader_validates_the_entire_listing_before_any_download(tmp_path, last, error):
    store = Store(tmp_path)
    await store.writer()([row(0)], [row(0)])
    client = store.client()
    registrations = client.list_job_results.return_value.data.return_value.data
    first = registrations[0]
    registrations.extend(first.model_copy(update={"name": f"result-{i}"}) for i in range(998))
    registrations.append(first.model_copy(update={"name": "summary"}))
    registrations.append(first.model_copy(update={"name": "last", **last}))
    with pytest.raises(ValueError, match=error):
        read_checkpoints(client, workspace="ws", job_id="uid", attempt_id="attempt", tasks=store.tasks)
    client.list_job_results.assert_called_once_with(workspace="ws", name="uid", query_params={"attempt_id": "attempt"})
    client.download_job_result.assert_not_called()


def test_reader_never_downloads_after_a_listing_failure(tmp_path):
    store = Store(tmp_path)
    client = store.client()
    client.list_job_results.side_effect = RuntimeError("incomplete listing")
    with pytest.raises(RuntimeError, match="incomplete listing"):
        read_checkpoints(client, workspace="ws", job_id="uid", attempt_id="attempt", tasks=store.tasks)
    client.download_job_result.assert_not_called()


@pytest.mark.parametrize("reward", [0, 1])
@pytest.mark.parametrize("retried", [False, True])
async def test_confirmed_scalar_survives_live_and_recovered_scoring(tmp_path, reward, retried):
    store = Store(tmp_path, size=1)
    reply = row(0, reward=reward)
    reply["_nhx_collector_record"]["reward"] = reward
    if retried:
        reply["_ng_failure_events"] = {"a": {**UPLOAD, "stage": "agent", "details": {"sandbox_id": "s"}}}
        reply["_nhx_collector_record"]["_ng_failure_events"] = {
            **reply["_ng_failure_events"],
            "c": {**UPLOAD, "event_id": "c", "cause_id": "a", "failure_kind": "example:retry"},
        }
    live = await store.live_score(tmp_path, reply)
    recovered = await store.read().score(store.tasks, tmp_path)
    assert json.loads(store.files[f"checkpoint-0-{POD}"])["row"] == reply
    for result in (live, recovered):
        assert result.trials[0].status == "completed"
        assert result.trials[0].metadata["reward"] == reward
        assert result.scores[0].status == "completed"
        assert [(output.name, output.value) for output in result.scores[0].outputs] == [("reward", reward)]


@pytest.mark.parametrize("reward", [0, 1])
@pytest.mark.parametrize("zero", [False, True])
@pytest.mark.parametrize(
    ("source", "evidence"),
    [
        ("missing", {}),
        ("reply", {"_ng_failure_events": [UPLOAD]}),
        ("reply", {"_ng_failure_events": {"a": UPLOAD, "b": RESEND}}),
        ("reply", {"_ng_failure_events_omitted": True}),
        ("collector", {"_ng_failure_events": {"wrong": UPLOAD}}),
        ("collector", {"_ng_failure_events": {"a": None}}),
        ("collector", {"_ng_failure_events": {"a": {"event_id": "a"}}}),
        ("collector", {"_ng_failure_events": {"a": {**UPLOAD, "stage": "bad-stage"}}}),
        ("reply", {"_ng_failure_events": {"a": {**UPLOAD, "http_status": 999}}}),
        ("reply", {"_ng_failure_events": {"a": {**UPLOAD, "failure_kind": "unknown"}}}),
        ("reply", {"_ng_failure_events": {"a": {**UPLOAD, "failure_reason": 4}}}),
        ("collector", {"_ng_failure_events": {"a": {**UPLOAD, "details": {"request_upload_complete": True}}}}),
        ("collector", {"_ng_failure_events": {"a": {**UPLOAD, "cause_id": "missing"}}}),
        ("collector", {"_ng_failure_events": {"a": {**UPLOAD, "cause_id": "a"}}}),
        ("collector", {"_ng_failure_id": "missing"}),
        ("collector", {"_ng_failure_events": {"b": RESEND}}),
        ("collector", {"_ng_failure_events_omitted": True}),
        ("collector", {"mask_sample": True}),
    ],
)
async def test_unreliable_evidence_suppresses_reward_and_zero_in_both_paths(tmp_path, reward, zero, source, evidence):
    store = Store(tmp_path, size=1)
    reply = row(0, reward=reward)
    collector = reply["_nhx_collector_record"]
    if zero:
        for item in (reply, collector):
            item.update(_ng_failure_class="agent_run_error", _ng_failure_counts_as_zero=True)
    if source == "missing":
        reply.pop("_nhx_collector_record")
    else:
        (reply if source == "reply" else collector).update(evidence)
    live = await store.live_score(tmp_path, reply)
    recovered = await store.read().score(store.tasks, tmp_path)
    saved = json.loads(store.files[f"checkpoint-0-{POD}"])["row"]
    assert saved == reply and saved["reward"] == reward
    for result in (live, recovered):
        trial = result.trials[0]
        assert trial.status == "failed" and trial.metadata["reward"] is None
        assert "gym_count_as_zero" not in trial.metadata
        assert result.scores[0].status == "failed" and not result.scores[0].outputs


@pytest.mark.parametrize("failure", ["model_request_error", "agent_run_error"])
@pytest.mark.parametrize("authorized", [False, True])
async def test_only_the_collector_can_count_a_failed_trial_as_zero(tmp_path, failure, authorized):
    store = Store(tmp_path, size=1)
    reply = row(0, _ng_failure_class=failure, _ng_failure_record={"failure": {"failure_kind": failure}})
    collector = reply["_nhx_collector_record"]
    collector.update(_ng_failure_class=failure, _ng_failure_record=reply["_ng_failure_record"])
    (collector if authorized else reply)["_ng_failure_counts_as_zero"] = True
    live = await store.live_score(tmp_path, reply)
    recovered = await store.read().score(store.tasks, tmp_path)
    assert json.loads(store.files[f"checkpoint-0-{POD}"])["row"] == reply
    for result in (live, recovered):
        trial = result.trials[0]
        assert trial.status == "failed" and trial.metadata["reward"] is None
        assert trial.metadata.get("gym_count_as_zero", False) is authorized
        assert [output.value for output in result.scores[0].outputs] == ([0] if authorized else [])


async def test_omission_without_collector_record_remains_skipped(tmp_path):
    store = Store(tmp_path, size=1)
    reply = {"_ng_task_index": 0, "_ng_rollout_index": 0, "_ng_omitted": True, "_ng_failure_class": "skipped"}
    live = await store.live_score(tmp_path, reply)
    recovered = await store.read().score(store.tasks, tmp_path)
    assert json.loads(store.files[f"checkpoint-0-{POD}"])["row"] == reply
    for result in (live, recovered):
        assert result.trials[0].metadata["_ng_omitted"] is True
        assert result.trials[0].metadata["reward"] is None
        assert not result.scores[0].outputs


async def test_dynamic_reward_components_are_rejected_after_registration_in_both_paths(tmp_path):
    store = Store(tmp_path, size=1)
    reply = row(0, reward=1, reward_components={"exact": 1})
    with pytest.raises(ValueError, match="reward_components"):
        await store.live_score(tmp_path, reply)
    assert json.loads(store.files[f"checkpoint-0-{POD}"])["row"] == reply
    with pytest.raises(ValueError, match="reward_components"):
        await store.read().score(store.tasks, tmp_path)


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


@pytest.mark.parametrize("invalid_id", [[], "", None])
async def test_bad_rollout_id_without_collector_invalidates_before_registration(tmp_path, invalid_id):
    store = Store(tmp_path)
    reply = row(0, _ng_rollout_id=invalid_id)
    reply.pop("_nhx_collector_record")
    with pytest.raises(ValueError, match="identity"):
        await store.writer()([row(0)], [reply])
    assert store.calls == [f"validation-failed-{POD}"]


async def test_rollout_id_cannot_be_reused_across_task_indices(tmp_path):
    store = Store(tmp_path)
    writer = store.writer()
    await writer([row(0)], [row(0)])
    reply = row(1, _ng_rollout_id="r-0")
    reply["_nhx_collector_record"]["_ng_rollout_id"] = "r-0"
    with pytest.raises(ValueError, match="duplicate"):
        await writer([row(1)], [reply])
    assert store.calls == [f"checkpoint-0-{POD}", f"validation-failed-{POD}"]


async def test_duplicate_launch_failure_is_durable(tmp_path):
    store = Store(tmp_path)
    writer = store.writer()
    with pytest.raises(ValueError, match="duplicate launch"):
        await writer.duplicate_launch(0)
    assert json.loads(store.files[f"validation-failed-{POD}"])["cause"] == "duplicate launch"
    with pytest.raises(ValueError, match="validation"):
        store.read()
