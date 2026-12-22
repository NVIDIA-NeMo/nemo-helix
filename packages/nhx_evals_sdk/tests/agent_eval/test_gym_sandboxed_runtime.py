# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for collecting Gym rollouts from a sandboxed host rather than the local ``gym`` CLI.

The host is faked at the HTTP boundary; everything on this side of it is the real path -- real
tasks from :func:`discover_gym_tasks`, the real dataset materialization, and the real rollout
parser. That is deliberate: the runner's whole claim is that only the *collection* step differs
from the CLI runner, so the test exercises the parts that are supposed to be shared.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from nhx_evals_sdk.agent_eval.runtimes.gym import discover_gym_tasks, sandboxed
from nhx_evals_sdk.agent_eval.runtimes.gym.records import NG_ROLLOUT_INDEX, NG_TASK_INDEX
from nhx_evals_sdk.agent_eval.runtimes.gym.results import GYM_FAILURE_RECORD
from nhx_evals_sdk.agent_eval.runtimes.gym.sandboxed import (
    MODEL_CALLS_RESULT_KEY,
    PROXY_AUTH_HEADER,
    SandboxedGymAgentTaskRunner,
    SandboxedGymRuntimeConfig,
    _stamp_rollout_indices,
)
from nhx_evals_sdk.agent_eval.tasks import AgentEvalRunConfig
from nhx_evals_sdk.agent_eval.trials import AgentEvalTrialStatus, TrialError
from nhx_evals_sdk.values.evidence import EVIDENCE_FORMAT_OTLP, EVIDENCE_TRACE
from pydantic import ValidationError

ROLLOUT_URL = "http://gym-host.example/rollouts/run"


@pytest.mark.parametrize(
    "invalid",
    [{"auth_token": {"token": "LEAKME"}}, {"headers": {"Authorization": {"token": "LEAKME"}}}],
)
def test_sandboxed_gym_validation_error_does_not_echo_credentials(invalid: dict[str, Any]) -> None:
    """Malformed auth tokens and proxy headers stay out of validation error text."""
    with pytest.raises(ValidationError) as excinfo:
        SandboxedGymRuntimeConfig.model_validate({"rollout_url": ROLLOUT_URL, **invalid})
    assert "LEAKME" not in str(excinfo.value)


@pytest.fixture
def tasks(tmp_path: Path) -> list:
    dataset = tmp_path / "dataset.jsonl"
    dataset.write_text(
        json.dumps({"responses_create_params": {"input": "What is 2 + 2?"}})
        + "\n"
        + json.dumps({"responses_create_params": {"input": "Capital of France?"}})
        + "\n",
        encoding="utf-8",
    )
    return discover_gym_tasks(dataset)


class _FakeHost:
    """Records what was posted and answers with rollout records keyed by the caller's own index."""

    def __init__(
        self,
        *,
        status: int = 200,
        body: Any = None,
        content: bytes | None = None,
        rewards: dict[int, float] | None = None,
        model_calls: list[dict[str, Any]] | None = None,
    ) -> None:
        self.requests: list[httpx.Request] = []
        self.posted: list[dict[str, Any]] = []
        self.payload: dict[str, Any] = {}
        self._status = status
        self._body = body
        self._content = content
        self._rewards = rewards
        self._model_calls = model_calls

    def transport(self) -> httpx.MockTransport:
        def handle(request: httpx.Request) -> httpx.Response:
            self.requests.append(request)
            self.payload = json.loads(request.content.decode())
            self.posted = self.payload["examples"]
            if self._content is not None:
                return httpx.Response(self._status, content=self._content)
            if self._body is not None or self._status >= 400:
                return httpx.Response(self._status, json=self._body if self._body is not None else {"error": "boom"})
            rewards = self._rewards if self._rewards is not None else {}
            results = [
                {
                    NG_TASK_INDEX: example[NG_TASK_INDEX],
                    # Echoed, never invented: Gym's `run_examples` copies the row's identity onto
                    # the result and assigns nothing of its own. A fake that supplies an index the
                    # caller failed to send would hide exactly the bug this mirrors.
                    NG_ROLLOUT_INDEX: example.get(NG_ROLLOUT_INDEX),
                    "reward": rewards.get(example[NG_TASK_INDEX], 1.0),
                    "response": {"output": f"answer-{example[NG_TASK_INDEX]}"},
                    **({MODEL_CALLS_RESULT_KEY: self._model_calls} if self._model_calls else {}),
                }
                for example in self.posted
            ]
            return httpx.Response(200, json={"results": results})

        return httpx.MockTransport(handle)


def bind_http_transport(monkeypatch: pytest.MonkeyPatch, transport: httpx.MockTransport) -> None:
    """Point the runner's ``AsyncClient`` at ``transport``. Typed kwargs so ty can check the call."""
    original = httpx.AsyncClient

    def bound(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        kwargs["transport"] = transport
        return original(*args, **kwargs)

    monkeypatch.setattr(sandboxed, "AsyncClient", bound)


def runner_against(host: _FakeHost, monkeypatch: pytest.MonkeyPatch, **overrides: Any) -> SandboxedGymAgentTaskRunner:
    """A runner whose HTTP client is bound to ``host``."""
    bind_http_transport(monkeypatch, host.transport())
    return SandboxedGymAgentTaskRunner(config=SandboxedGymRuntimeConfig(rollout_url=ROLLOUT_URL, **overrides))


async def test_rollouts_from_the_host_are_attributed_to_the_right_tasks(tasks, tmp_path, monkeypatch) -> None:
    # The property the whole design turns on: identity assigned here survives the hop and comes
    # back joinable. Distinct rewards make a swapped attribution visible rather than plausible.
    host = _FakeHost(rewards={0: 1.0, 1: 0.0})
    runner = runner_against(host, monkeypatch)

    trials = await runner.run_tasks(tasks, AgentEvalRunConfig(work_dir=tmp_path))

    rewards = {trial.task_id: trial.metadata["reward"] for trial in trials}
    assert rewards[tasks[0].id] == 1.0
    assert rewards[tasks[1].id] == 0.0


async def test_the_examples_posted_carry_the_index_we_stamped(tasks, tmp_path, monkeypatch) -> None:
    # The host cannot attribute anything we did not stamp, so this is the precondition for the
    # test above rather than a restatement of it.
    host = _FakeHost()
    runner = runner_against(host, monkeypatch)

    await runner.run_tasks(tasks, AgentEvalRunConfig(work_dir=tmp_path))

    assert [example[NG_TASK_INDEX] for example in host.posted] == [0, 1]
    assert all("responses_create_params" in example for example in host.posted)


async def test_mcqa_preserves_bundled_route_and_defaults_only_unassigned_rows(tmp_path, monkeypatch) -> None:
    dataset = tmp_path / "mcqa.jsonl"
    row = {"task_source": "mcqa", "responses_create_params": {"input": "Choose A or B"}}
    bundled = {**row, "agent_ref": {"name": "mcqa_simple_agent"}}
    dataset.write_text(json.dumps(bundled) + "\n" + json.dumps(row) + "\n")
    host = _FakeHost()
    runner = runner_against(host, monkeypatch, agent_ref_name="simple_agent")

    await runner.run_tasks(discover_gym_tasks(dataset), AgentEvalRunConfig(work_dir=tmp_path))

    assert [(r["task_source"], r["agent_ref"]["name"]) for r in host.posted] == [
        ("mcqa", "mcqa_simple_agent"),
        ("mcqa", "simple_agent"),
    ]


async def test_each_repeat_becomes_its_own_trial(tasks, tmp_path, monkeypatch) -> None:
    host = _FakeHost()
    runner = runner_against(host, monkeypatch, num_repeats=3)

    trials = await runner.run_tasks(tasks, AgentEvalRunConfig(work_dir=tmp_path))

    assert len(host.requests) == 1
    assert len(trials) == 6
    for task in tasks:
        task_trials = [trial for trial in trials if trial.task_id == task.id]
        assert sorted(trial.metadata[NG_ROLLOUT_INDEX] for trial in task_trials) == [0, 1, 2]
    assert len({trial.id for trial in trials}) == 6, "repeats of one task must not share a trial id"


async def test_without_a_collector_the_whole_run_is_one_post_of_examples(tasks, tmp_path, monkeypatch) -> None:
    host = _FakeHost()
    runner = runner_against(host, monkeypatch, num_repeats=2)

    await runner.run_tasks(tasks, AgentEvalRunConfig(work_dir=tmp_path))

    assert len(host.requests) == 1
    assert list(host.payload) == ["examples"], "the host's /rollouts/run contract is `examples` alone"
    assert len(host.posted) == 4


async def test_an_injected_collector_replaces_the_post(tasks, tmp_path, monkeypatch) -> None:
    """A caller holding a session collects through it instead, e.g. chunked with retries."""
    host = _FakeHost(rewards={0: 1.0, 1: 0.0}, model_calls=[_model_call("c0", 1788534870.5)])
    transport = host.transport()
    bind_http_transport(monkeypatch, transport)
    batches: list[list[dict[str, Any]]] = []

    async def collect(examples: list[dict[str, Any]]) -> list[Any]:
        batches.append(examples)
        records: list[Any] = []
        for start in range(0, len(examples), 3):
            async with httpx.AsyncClient(transport=transport) as client:
                response = await client.post(ROLLOUT_URL, json={"examples": examples[start : start + 3]})
            records.extend(response.json()["results"])
        return [*records, "not a record"]

    runner = SandboxedGymAgentTaskRunner(
        config=SandboxedGymRuntimeConfig(rollout_url=ROLLOUT_URL, num_repeats=3), collect=collect
    )

    trials = await runner.run_tasks(tasks, AgentEvalRunConfig(work_dir=tmp_path))

    (batch,) = batches
    assert [(e[NG_TASK_INDEX], e[NG_ROLLOUT_INDEX]) for e in batch] == [(t, r) for t in (0, 1) for r in range(3)]
    assert len(host.requests) == 2
    assert len(trials) == 6
    rewards = {trial.task_id: {trial.metadata["reward"]} for trial in trials}
    assert rewards == {tasks[0].id: {1.0}, tasks[1].id: {0.0}}
    assert all(trial.evidence and trial.evidence.get("ng_trajectory") for trial in trials), (
        "captures returned through the collector must still be unpacked"
    )


async def test_the_auth_token_is_sent_as_the_proxy_header(tasks, tmp_path, monkeypatch) -> None:
    host = _FakeHost()
    runner = runner_against(host, monkeypatch, auth_token="tok-123", headers={"X-Extra": "kept"})

    await runner.run_tasks(tasks, AgentEvalRunConfig(work_dir=tmp_path))

    sent = host.requests[0].headers
    assert sent[PROXY_AUTH_HEADER] == "tok-123"
    assert sent["X-Extra"] == "kept", "caller-supplied headers must survive alongside the token"


async def test_no_auth_header_is_sent_when_no_token_is_configured(tasks, tmp_path, monkeypatch) -> None:
    # An unauthenticated proxy is a valid configuration; sending an empty token would fail closed
    # against it for no reason.
    host = _FakeHost()
    runner = runner_against(host, monkeypatch)

    await runner.run_tasks(tasks, AgentEvalRunConfig(work_dir=tmp_path))

    assert PROXY_AUTH_HEADER not in host.requests[0].headers


async def test_an_http_error_names_the_host_and_carries_its_body(tasks, tmp_path, monkeypatch) -> None:
    """The body says which example or server failed; the status code alone does not."""
    host = _FakeHost(status=502, body={"error": {"message": "resources_server crashed"}})
    runner = runner_against(host, monkeypatch)

    with pytest.raises(RuntimeError) as excinfo:
        await runner.run_tasks(tasks, AgentEvalRunConfig(work_dir=tmp_path))

    message = str(excinfo.value)
    assert "502" in message
    assert ROLLOUT_URL in message
    assert "resources_server crashed" in message


async def test_an_error_carried_on_a_200_is_still_a_failure(tasks, tmp_path, monkeypatch) -> None:
    """The host commits its 200 before the batch finishes, so late failures ride the body.

    It answers early on purpose: the sandbox proxy gives up on a request whose first byte has not
    arrived, and a batch outlasts that. Reading only the status would call a deadline or a crashed
    environment a success and then blame the run for having no results.
    """
    host = _FakeHost(body={"error": {"code": "deadline_exceeded", "message": "abandoned after 1800s"}})
    runner = runner_against(host, monkeypatch)

    with pytest.raises(RuntimeError) as excinfo:
        await runner.run_tasks(tasks, AgentEvalRunConfig(work_dir=tmp_path))

    message = str(excinfo.value)
    assert "deadline_exceeded" in message
    assert "abandoned after 1800s" in message
    assert ROLLOUT_URL in message


async def test_a_heartbeat_only_200_names_the_host_as_the_failure(tasks, tmp_path, monkeypatch) -> None:
    """OOMKill after the host committed 200 leaves heartbeats and no envelope.

    The orchestrator classifies that as the sandbox dying. This runner is a second client of the
    same host; it must not surface a JSON decode error that looks like a bug in the evaluator.
    """
    host = _FakeHost(content=b"     ")
    runner = runner_against(host, monkeypatch)

    with pytest.raises(RuntimeError) as excinfo:
        await runner.run_tasks(tasks, AgentEvalRunConfig(work_dir=tmp_path))

    message = str(excinfo.value)
    assert ROLLOUT_URL in message
    assert "JSON" not in message
    assert "error" in message.lower() or "results" in message.lower()


async def test_a_body_free_200_names_both_causes(tasks, tmp_path, monkeypatch) -> None:
    """Zero bytes, not even heartbeat padding.

    A host that died before writing and a silent host whose request the proxy truncated arrive
    identically, because without a Content-Length the body ends at the close. The runner must
    offer both and the check for each, not pick one.
    """
    host = _FakeHost(content=b"")
    runner = runner_against(host, monkeypatch)
    # The runner times its own POST; a MockTransport answers instantly, so stand in for the wait.
    monkeypatch.setattr(
        "nhx_evals_sdk.agent_eval.runtimes.gym.sandboxed.monotonic",
        _clock_advancing_by(180.0),
    )

    with pytest.raises(RuntimeError) as excinfo:
        await runner.run_tasks(tasks, AgentEvalRunConfig(work_dir=tmp_path))

    message = str(excinfo.value)
    assert ROLLOUT_URL in message
    assert "OOMKill" in message
    assert "predates the rollout heartbeat" in message


async def test_a_body_free_200_that_arrived_fast_blames_the_sandbox_alone(tasks, tmp_path, monkeypatch) -> None:
    host = _FakeHost(content=b"")
    runner = runner_against(host, monkeypatch)
    monkeypatch.setattr(
        "nhx_evals_sdk.agent_eval.runtimes.gym.sandboxed.monotonic",
        _clock_advancing_by(2.0),
    )

    with pytest.raises(RuntimeError) as excinfo:
        await runner.run_tasks(tasks, AgentEvalRunConfig(work_dir=tmp_path))

    message = str(excinfo.value)
    assert "OOMKilled" in message
    assert "heartbeat" not in message


def _clock_advancing_by(delta: float):
    """A monotonic clock whose second reading is ``delta`` later than its first."""
    readings = iter((0.0, delta))

    def _clock() -> float:
        return next(readings, delta)

    return _clock


async def test_a_non_json_200_names_the_host_rather_than_the_decoder(tasks, tmp_path, monkeypatch) -> None:
    """A non-empty body that is not JSON is a broken response contract, not an evaluator bug.

    `json.JSONDecodeError` is a `ValueError`, so leaving it unwrapped escapes every caller that
    guards this runner for `RuntimeError`.
    """
    host = _FakeHost(content=b"   <html>502 Bad Gateway</html>")
    runner = runner_against(host, monkeypatch)

    with pytest.raises(RuntimeError) as excinfo:
        await runner.run_tasks(tasks, AgentEvalRunConfig(work_dir=tmp_path))

    message = str(excinfo.value)
    assert ROLLOUT_URL in message
    assert "502 Bad Gateway" in message  # the undecodable body itself, so the reader can place it


async def test_a_non_utf8_200_names_the_host_rather_than_the_decoder(tasks, tmp_path, monkeypatch) -> None:
    # Decoded strictly: errors="replace" would hand the parser U+FFFD where the host wrote data,
    # and a corrupt batch would score rather than fail.
    host = _FakeHost(content=b'{"results": [\xff\xfe]}')
    runner = runner_against(host, monkeypatch)

    with pytest.raises(RuntimeError) as excinfo:
        await runner.run_tasks(tasks, AgentEvalRunConfig(work_dir=tmp_path))

    assert ROLLOUT_URL in str(excinfo.value)


async def test_a_response_without_a_results_list_is_refused(tasks, tmp_path, monkeypatch) -> None:
    # Reaching the parser with nothing collected would surface as "no rollouts", blaming the run
    # for what is a malformed reply.
    host = _FakeHost(body={"unexpected": True})
    runner = runner_against(host, monkeypatch)

    with pytest.raises(RuntimeError, match="no `results` list"):
        await runner.run_tasks(tasks, AgentEvalRunConfig(work_dir=tmp_path))


async def test_a_task_the_host_never_answered_fails_the_run(tasks, tmp_path, monkeypatch) -> None:
    """Partial collection must not read as a completed evaluation with fewer tasks."""

    def handle(request: httpx.Request) -> httpx.Response:
        example = json.loads(request.content.decode())["examples"][0]
        return httpx.Response(
            200,
            json={"results": [{NG_TASK_INDEX: example[NG_TASK_INDEX], NG_ROLLOUT_INDEX: 0, "reward": 1.0}]},
        )

    bind_http_transport(monkeypatch, httpx.MockTransport(handle))
    runner = SandboxedGymAgentTaskRunner(config=SandboxedGymRuntimeConfig(rollout_url=ROLLOUT_URL))

    with pytest.raises(RuntimeError, match=r"no rollout for 1 of 2 requested task") as excinfo:
        await runner.run_tasks(tasks, AgentEvalRunConfig(work_dir=tmp_path))

    # The check that fires is the CLI runner's own, reached because this runner writes the records
    # where that parser reads them -- which is the reuse claim, stated as a test.
    assert "will not be scored" in str(excinfo.value)


def _host_answering(monkeypatch: pytest.MonkeyPatch, records_by_task: dict[int, dict[str, Any]]) -> None:
    """Answer each posted example with its task's record from ``records_by_task``, identity echoed."""

    def handle(request: httpx.Request) -> httpx.Response:
        examples = json.loads(request.content.decode())["examples"]
        results = [
            {
                NG_TASK_INDEX: e[NG_TASK_INDEX],
                NG_ROLLOUT_INDEX: e[NG_ROLLOUT_INDEX],
                **records_by_task[e[NG_TASK_INDEX]],
            }
            for e in examples
        ]
        return httpx.Response(200, json={"results": results})

    bind_http_transport(monkeypatch, httpx.MockTransport(handle))


async def test_a_gym_failure_record_is_a_failed_trial_not_a_zero_score(tasks, tmp_path, monkeypatch) -> None:
    """The host returns Gym's failure records inline; Gym itself would have kept them out of the scores.

    A producer error scored as a completed 0.0 is indistinguishable from an agent that answered wrong,
    and the error that says otherwise is lost.
    """
    failure = {
        "reward": 0.0,
        "response": {"output": []},
        "_ng_failure_class": "remote_agent_error",
        "error": "RuntimeError: customer workload failed",
    }
    _host_answering(monkeypatch, {0: {"reward": 0.0, "response": {"output": "answer-0"}}, 1: failure})
    runner = SandboxedGymAgentTaskRunner(config=SandboxedGymRuntimeConfig(rollout_url=ROLLOUT_URL))

    trials = await runner.run_tasks(tasks, AgentEvalRunConfig(work_dir=tmp_path))

    by_task = {trial.task_id: trial for trial in trials}
    scored, failed = by_task[tasks[0].id], by_task[tasks[1].id]
    assert scored.status == AgentEvalTrialStatus.COMPLETED, "a real 0.0 must stay a completed score"
    assert scored.metadata["reward"] == 0.0
    assert failed.status == AgentEvalTrialStatus.FAILED
    assert failed.error == TrialError(type="remote_agent_error", message="RuntimeError: customer workload failed")
    assert failed.metadata["reward"] is None
    assert failed.metadata[GYM_FAILURE_RECORD] == {
        "_ng_failure_class": "remote_agent_error",
        "error": "RuntimeError: customer workload failed",
    }
    assert failed.evidence is not None
    assert failed.evidence.require("rollout_failures").ref == str(tmp_path / "gym_run" / "rollouts_failures.jsonl")


@pytest.mark.parametrize("scoring", ["gym", "external"])
async def test_marked_failure_preserves_diagnostics_and_only_scores_in_gym(tasks, tmp_path, monkeypatch, scoring):
    from nhx_evals_sdk.agent_eval.evaluator import AgentEvaluator
    from nhx_evals_sdk.metrics.string_check import StringCheckMetric

    failure = {
        "reward": 0.0,
        "mask_sample": True,
        "_ng_failure_class": "model_timeout",
        "_ng_failure_counts_as_zero": True,
        "error": "timed out",
    }
    _host_answering(monkeypatch, {0: failure, 1: {"reward": 1.0, "response": {"output": "answer"}}})
    runner = SandboxedGymAgentTaskRunner(config=SandboxedGymRuntimeConfig(rollout_url=ROLLOUT_URL, scoring=scoring))
    trials = await runner.run_tasks(tasks, AgentEvalRunConfig(work_dir=tmp_path))
    failed = next(trial for trial in trials if trial.task_id == tasks[0].id)
    assert failed.status == AgentEvalTrialStatus.FAILED
    assert failed.error == TrialError(type="model_timeout", message="timed out")
    assert failed.metadata["reward"] is None
    assert failed.metadata[GYM_FAILURE_RECORD]["_ng_failure_counts_as_zero"] is True
    check = StringCheckMetric(operation="equals", left_template="a", right_template="a")
    tasks[0] = tasks[0].model_copy(update={"metrics": [*tasks[0].metrics, check]})
    result = await AgentEvaluator().run(tasks=tasks, trials=trials)
    scores = [score for score in result.scores if score.trial_id == failed.id]
    assert len(scores) == 2
    assert [(s.metric_type, o.value) for s in scores for o in s.outputs] == (
        [("gym_reward", 0.0)] if scoring == "gym" else []
    )


async def test_a_routed_run_failure_is_a_failed_trial_that_names_its_cause(tasks, tmp_path, monkeypatch) -> None:
    """What Gym 0.7 builds for a failed agent `/run` once the host routes failures: no reward, no response.

    Gym's message is the transport error, which names only the status and URL; the cause is in the reply
    the agent's server sent, here the Inference Gateway refusing a missing image.
    """
    cause = '{"detail":"Image file default/finance-ocr-test#images/missing.png not found."}'
    failure = {
        "_ng_failure_class": "agent_run_error",
        "_ng_failure_type": "ClientResponseError",
        "_ng_failure_message": "500, message='Internal Server Error', url='http://127.0.0.1:5106/run'",
        "_ng_failure_http_status": 500,
        "_ng_failure_response_body": cause,
    }
    _host_answering(monkeypatch, {0: {"reward": 1.0, "response": {"output": "answer-0"}}, 1: failure})
    runner = SandboxedGymAgentTaskRunner(config=SandboxedGymRuntimeConfig(rollout_url=ROLLOUT_URL))

    trials = await runner.run_tasks(tasks, AgentEvalRunConfig(work_dir=tmp_path))

    by_task = {trial.task_id: trial for trial in trials}
    scored, failed = by_task[tasks[0].id], by_task[tasks[1].id]
    assert scored.status == AgentEvalTrialStatus.COMPLETED
    assert scored.metadata["reward"] == 1.0
    assert failed.status == AgentEvalTrialStatus.FAILED
    assert failed.metadata["reward"] is None
    assert failed.error is not None
    assert failed.error.type == "ClientResponseError"
    assert failed.error.message is not None
    assert "missing.png not found" in failed.error.message


async def test_a_kill_shaped_gym_record_keeps_its_diagnosis(tasks, tmp_path, monkeypatch) -> None:
    """Gym drops a kill-shaped failure so it can retry it on resume; nothing retries it here.

    Dropping it would turn the OOM the host reported into a bare "no rollout for this task".
    """
    _host_answering(
        monkeypatch,
        {
            0: {"reward": 1.0, "response": {"output": "answer-0"}},
            1: {"_ng_failure_class": "oom", "_ng_no_persist": True, "_ng_failure_message": "OOMKilled"},
        },
    )
    runner = SandboxedGymAgentTaskRunner(config=SandboxedGymRuntimeConfig(rollout_url=ROLLOUT_URL))

    trials = await runner.run_tasks(tasks, AgentEvalRunConfig(work_dir=tmp_path))

    (killed,) = [trial for trial in trials if trial.task_id == tasks[1].id]
    assert killed.status == AgentEvalTrialStatus.FAILED
    assert killed.error == TrialError(type="oom", message="OOMKilled")
    assert killed.metadata["reward"] is None


def test_runner_info_records_the_host_but_not_the_token() -> None:
    runner = SandboxedGymAgentTaskRunner(
        config=SandboxedGymRuntimeConfig(rollout_url=ROLLOUT_URL, auth_token="sk-secret-value", num_repeats=3)
    )

    info = runner.runner_info()

    assert info.name == "gym"
    assert info.config["mode"] == "sandboxed"
    assert info.config["rollout_url"] == ROLLOUT_URL
    assert info.config["num_repeats"] == 3
    assert info.config["timeout_s"] == 3600.0
    assert "sk-secret-value" not in json.dumps(info.config), "the token must not reach the run bundle"


def _model_call(call_id: str, started_at: float) -> dict[str, Any]:
    return {
        "model_call_id": call_id,
        "model_ref": {"name": "policy_model"},
        "status_code": 200,
        "started_at": started_at,
        "completed_at": started_at + 0.25,
        "latency_ttft_ms": 12.5,
        "response": {"usage": {"input_tokens": 5, "output_tokens": 2}},
    }


async def test_captures_from_the_host_become_timed_per_call_spans(tasks, tmp_path, monkeypatch) -> None:
    # The point of the whole hop: without the capture a trial's trace is one AGENT span and no
    # timing, which is what this runner produced before.
    host = _FakeHost(model_calls=[_model_call("c0", 1788534870.5), _model_call("c1", 1788534871.0)])
    runner = runner_against(host, monkeypatch)

    trials = await runner.run_tasks(tasks, AgentEvalRunConfig(work_dir=tmp_path))

    trial = trials[0]
    assert trial.evidence is not None
    resource_spans = await (await trial.evidence.trace(EVIDENCE_TRACE, format=EVIDENCE_FORMAT_OTLP)).resource_spans()
    llm = [
        span
        for resource_span in resource_spans
        for scope_spans in resource_span.scope_spans
        for span in scope_spans.spans
        for attribute in span.attributes
        if attribute.key == "openinference.span.kind" and attribute.value.string_value == "LLM"
    ]
    assert len(llm) == 2
    assert all(span.start_time_unix_nano > 0 and span.end_time_unix_nano > span.start_time_unix_nano for span in llm)


async def test_the_raw_capture_is_kept_as_its_own_evidence(tasks, tmp_path, monkeypatch) -> None:
    # The OTLP view is a projection of the capture, and a projection is not a reason to lose what it
    # was projected from.
    host = _FakeHost(model_calls=[_model_call("c0", 1788534870.5)])
    runner = runner_against(host, monkeypatch)

    trials = await runner.run_tasks(tasks, AgentEvalRunConfig(work_dir=tmp_path))

    assert trials[0].evidence is not None
    assert trials[0].evidence.get("ng_trajectory") is not None


async def test_the_transport_key_never_reaches_the_rollouts_file(tasks, tmp_path, monkeypatch) -> None:
    # `rollouts.jsonl` is read by the same parser as the CLI runner's output, so it has to be the
    # shape Gym itself would have written -- this key is ours, not Gym's.
    host = _FakeHost(model_calls=[_model_call("c0", 1788534870.5)])
    runner = runner_against(host, monkeypatch)

    await runner.run_tasks(tasks, AgentEvalRunConfig(work_dir=tmp_path))

    written = (tmp_path / "gym_run" / "rollouts.jsonl").read_text(encoding="utf-8")
    assert MODEL_CALLS_RESULT_KEY not in written


async def test_a_host_that_returns_no_captures_still_produces_trials(tasks, tmp_path, monkeypatch) -> None:
    # An older host, or a run where the work path was unwritable. The trial's reward and output
    # stand on their own; only the per-call timing is missing.
    runner = runner_against(_FakeHost(), monkeypatch)

    trials = await runner.run_tasks(tasks, AgentEvalRunConfig(work_dir=tmp_path))

    assert len(trials) == len(tasks)
    assert not (tmp_path / "gym_run" / "model_calls").exists()


async def test_examples_carry_a_rollout_index_so_gym_will_capture(tasks, tmp_path, monkeypatch) -> None:
    # `run_examples` assigns no `_ng_rollout_index` -- only `gym eval run`'s preprocessing does.
    # Without it Gym's `maybe_rollout_id_from_run_body` returns None and it writes *no capture at
    # all*. Found by running a real sandboxed rollout, whose capture directory stayed empty.
    host = _FakeHost()
    runner = runner_against(host, monkeypatch)

    await runner.run_tasks(tasks, AgentEvalRunConfig(work_dir=tmp_path))

    assert all(example.get(NG_ROLLOUT_INDEX) is not None for example in host.posted)


def test_rollout_indices_number_repeats_within_each_task() -> None:
    # Per task, not across the batch: the index distinguishes repeats of one task, and a global
    # counter would make every rollout look like a different task's first attempt.
    examples = [{NG_TASK_INDEX: 0}, {NG_TASK_INDEX: 1}, {NG_TASK_INDEX: 0}]

    _stamp_rollout_indices(examples)

    assert [example[NG_ROLLOUT_INDEX] for example in examples] == [0, 0, 1]


def test_a_caller_that_numbers_its_own_repeats_keeps_its_numbering() -> None:
    examples = [{NG_TASK_INDEX: 0, NG_ROLLOUT_INDEX: 7}, {NG_TASK_INDEX: 0}]

    _stamp_rollout_indices(examples)

    assert [example[NG_ROLLOUT_INDEX] for example in examples] == [7, 0]


def test_a_host_failure_surfaces_the_host_output_not_just_a_loopback_500() -> None:
    """The component servers report an upstream refusal as a 500 from 127.0.0.1.

    Without the host's own output the caller is left with that address and a Gym traceback, and
    the sandbox holding the real cause has already been destroyed.
    """
    message = sandboxed._host_error_message(
        "http://sandbox/proxy/8080/rollouts/run",
        {
            "code": "internal",
            "message": "ClientResponseError: 500, url='http://127.0.0.1:5902/run'",
            "host_output_tail": ["(policy_model) upstream returned 401 Unauthorized"],
        },
    )

    assert "(policy_model) upstream returned 401 Unauthorized" in message
    assert "gym host output" in message, "the tail must be labelled, not spliced into the summary"
    assert "ClientResponseError" in message, "the host's own error still has to survive"


def test_a_host_failure_without_output_reads_as_before() -> None:
    message = sandboxed._host_error_message("http://sandbox/run", {"code": "internal", "message": "boom"})

    assert "gym host output" not in message
    assert "boom" in message


def test_a_non_mapping_error_is_still_rendered() -> None:
    """Older hosts send a bare string; it must not become a stack trace in the caller."""
    assert "plain failure" in sandboxed._host_error_message("http://sandbox/run", "plain failure")


async def test_a_503_bootstrap_failure_renders_the_envelope_it_carried(tasks, tmp_path, monkeypatch) -> None:
    """A host that failed to bootstrap answers 503 with the same envelope a 200 would carry.

    Truncating the raw body instead drops the output tail, which is ordered oldest first, so the
    cut lands on the traceback that says why the host never started.
    """
    tail = [f"bootstrap line {index}" for index in range(80)]
    host = _FakeHost(
        status=503,
        body={
            "error": {
                "code": "bootstrap_failed",
                "message": "PolicyCredentialRejected: the policy endpoint rejected the configured credential",
                "host_output_tail": tail,
            }
        },
    )
    runner = runner_against(host, monkeypatch)

    with pytest.raises(RuntimeError) as excinfo:
        await runner.run_tasks(tasks, AgentEvalRunConfig(work_dir=tmp_path))

    message = str(excinfo.value)
    assert "rejected the configured credential" in message
    assert "gym host output" in message, "the tail must be labelled, not left as raw JSON"
    assert "bootstrap line 0" in message, "the oldest line is where the traceback starts"
    assert "bootstrap line 79" in message


@pytest.mark.parametrize("injected", [False, True])
@pytest.mark.parametrize("scoring", ["gym", "external"])
async def test_execute_only_selection_and_protocol_failure(tmp_path, monkeypatch, injected, scoring):
    dataset = tmp_path / "dataset.jsonl"
    dataset.write_text("".join(json.dumps({"responses_create_params": {"input": str(i)}}) + "\n" for i in range(3)))
    tasks = discover_gym_tasks(dataset)
    completion = {
        "response": {"output": "Paris"},
        "score": 0.8,
        "execute_only": True,
        "reward_components": {"correctness": 0.6},
    }
    records = {
        0: completion,
        1: {**completion, "reward": 0.0},
        2: {
            "_ng_failure_class": "environment_protocol_violation",
            "_ng_failure_type": "InvalidRolloutResult",
            "_ng_failure_terminal": True,
            "_ng_failure_message": "invalid reward",
        },
    }
    _host_answering(monkeypatch, records)

    async def collect(examples):
        return [{**row, **records[row[NG_TASK_INDEX]]} for row in examples]

    runner = SandboxedGymAgentTaskRunner(
        config=SandboxedGymRuntimeConfig(rollout_url=ROLLOUT_URL, scoring=scoring, reward_key="score"),
        collect=collect if injected else None,
    )
    unscored, scored, invalid = await runner.run_tasks(tasks, AgentEvalRunConfig(work_dir=tmp_path))
    for trial in (unscored, scored):
        assert trial.status == AgentEvalTrialStatus.COMPLETED and trial.error is None
        assert trial.output is not None and trial.output.response == {"output": "Paris"}
    assert unscored.metadata["reward"] is None and "reward_components" not in unscored.metadata
    assert scored.metadata["reward"] == (0.8 if scoring == "gym" else None)
    assert scored.metadata.get("reward_components") == ({"correctness": 0.6} if scoring == "gym" else None)
    assert invalid.status == AgentEvalTrialStatus.FAILED
    assert invalid.output is not None and invalid.output.response is None
    assert (
        invalid.error is not None
        and invalid.error.type == "InvalidRolloutResult"
        and invalid.metadata["reward"] is None
    )


def test_private_capture_ids_are_unique_bound_to_indices_and_safe(tmp_path):
    from nhx_evals_sdk.agent_eval.runtimes.gym.results import capture_filename

    rows: list[dict[str, Any]] = [{NG_TASK_INDEX: 1}, {NG_TASK_INDEX: 2}, {NG_TASK_INDEX: 1}]
    _stamp_rollout_indices(rows, private_ids=True)
    assert len({r["_ng_rollout_id"] for r in rows}) == 3
    for row in rows:
        rid = row["_ng_rollout_id"]
        assert len(bytes.fromhex(rid)) >= 16
        assert capture_filename(row) == rid + ".capture.jsonl"
        assert capture_filename(row | {"_ng_attempt_index": 2}) == rid + "-a2.capture.jsonl"
        assert capture_filename(row | {"_ng_rollout_id": "../private"}) is None
    private = {"metadata": "not a prompt"}
    records = [{**row, MODEL_CALLS_RESULT_KEY: [private]} for row in reversed(rows)]
    folder = sandboxed._unpack_model_call_captures(records, tmp_path)
    assert folder is not None
    assert {p.name for p in folder.iterdir()} == {capture_filename(row) for row in rows}
    with pytest.raises(ValueError):
        _stamp_rollout_indices(rows, private_ids=True)
