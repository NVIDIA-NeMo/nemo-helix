# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Run the host's flat reply contract against the image's Gym collector without a deployment."""

import asyncio
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory

# Gym and OmegaConf are supplied by the image only.
from nemo_gym.rollouts.rollout_collection import (  # ty: ignore[unresolved-import]
    RolloutCollectionConfig,
    RolloutCollectionHelper,
)
from nemo_gym.rollouts.rollout_outcomes import RolloutFailureRecord  # ty: ignore[unresolved-import]
from nemo_gym.rollouts.rollout_recovery import IncompleteEvaluationError  # ty: ignore[unresolved-import]
from omegaconf import OmegaConf  # ty: ignore[unresolved-import]
from sandboxed_gym.runtime import gym_host_runtime as host

FIXTURES = Path(os.environ.get("GYM_FIXTURES", "packages/sandboxed_gym/tests/fixtures"))
CASES = json.loads((FIXTURES / "flat_replies.json").read_text())


class Response:
    ok = True
    status = 200
    headers = {}

    def __init__(self, reply):
        self.reply = reply

    async def read(self):
        if isinstance(self.reply, bytes):
            return self.reply
        return json.dumps(self.reply).encode()

    def release(self):
        pass


class Transport:
    global_config_dict = OmegaConf.create(
        {
            "agent": {"responses_api_agents": {"simple_agent": {}}},
            "env": {
                "environment_servers": {
                    "legacy_agent": {"agent_server": {"type": "responses_api_agents", "name": "agent"}}
                }
            },
            "environment_server_routes": {"native": "env"},
        }
    )

    async def post(self, *, json, **kwargs):
        if "episode_id" in json:
            return Response(
                {
                    "episode_id": json["episode_id"],
                    "task_id": json["task"]["task_id"],
                    "result": {"answer": "native"},
                    "_ng_no_persist": True,
                }
            )
        case = CASES[int(json["responses_create_params"]["input"])]
        return Response(case["raw_body"].encode() if "raw_body" in case else case["reply"])


class Collector(RolloutCollectionHelper):
    def setup_server_client(self, head_server_config=None):
        return Transport()


def example(index):
    return {"responses_create_params": {"input": str(index)}, "agent_ref": {"name": "agent"}}


async def collect(root, rows, **options):
    root.mkdir(exist_ok=True)
    (root / "input.jsonl").write_text("".join(json.dumps(row) + "\n" for row in rows))
    config = RolloutCollectionConfig(
        input_jsonl_fpath=str(root / "input.jsonl"),
        output_jsonl_fpath=str(root / "rollouts.jsonl"),
        disable_aggregation=True,
        num_samples_in_parallel=1,
        dispatch_reservation_interval_s=0,
        **options,
    )
    await Collector().run_from_config(config)


def check_records(records):
    assert sorted(r["_ng_task_index"] for r in records) == list(range(len(CASES)))
    for record in records:
        case = CASES[record["_ng_task_index"]]
        assert record.get("_ng_failure_class", "completed") == case["class"], (case, record)
        assert record.get("_ng_failure_counts_as_zero") is case.get("zero"), record
        if case["class"] == "environment_protocol_violation":
            assert record["_ng_failure_type"] == case.get("error_type", "InvalidRolloutResult")
            assert record["_ng_failure_terminal"] is True
            if "raw_body" in case:
                assert record["_ng_failure_http_status"] == 200 and record["_ng_failure_message"]
        if case["class"] == "skipped":
            assert record["_ng_omitted"] and "reward" not in record and "response" not in record
        if case["class"] == "model_request_error":
            assert record["_ng_failure_legacy_class"] == "agent_run_error"
            assert not record.get("_ng_omitted_rollout") and record["_ng_failure_response_body"] == "detail"


async def main(root):
    collector = Collector()
    rows = [example(i) for i in range(len(CASES))]
    for task in collector.run_outcomes(collector.preprocess_examples(rows)):
        row, outcome = await task
        case = CASES[row["_ng_task_index"]]
        if isinstance(outcome, RolloutFailureRecord):
            expected = outcome.sidecar_failure_class
        else:
            expected = "skipped" if outcome.get("_ng_no_persist") else "completed"
        assert expected == case["class"], (case, outcome)

    results = await host._collect_rollout_results(rows, None, collector, route_failures_to_sidecar=True)
    check_records(results)
    (root / "host.json").write_text(json.dumps(results))
    await collect(root, rows, route_failures_to_sidecar=True)
    check_records(
        [
            json.loads(line)
            for name in ("rollouts", "rollouts_failures")
            for line in (root / f"{name}.jsonl").read_text().splitlines()
        ]
    )

    native = collector.preprocess_examples(
        [{"task_id": {"taskset": "native", "task_id": "one"}, "task_input": {}}],
        global_config_dict=Transport.global_config_dict,
    )
    assert host._native_task(native[0])
    (task,) = collector.run_outcomes(native)
    _, outcome = await task
    assert outcome["answer"] == "native" and "_ng_no_persist" not in outcome, outcome

    invalid = [row for row, case in zip(rows, CASES, strict=True) if case["class"] == "environment_protocol_violation"][
        :4
    ]
    omitted = [row for row, case in zip(rows, CASES, strict=True) if case["class"] == "skipped"]
    for i, (batch, options, reason) in enumerate(
        [
            (invalid, {}, "answered 3 of 3"),
            (invalid[:2], {}, "answered 2 of 2"),
            (invalid, {"environment_protocol_violation_stop_after": 0}, "None of the 4"),
            (omitted, {}, "None of the 1"),
        ]
    ):
        try:
            await collect(root / str(i), batch, route_failures_to_sidecar=True, **options)
        except IncompleteEvaluationError as error:
            assert reason in str(error), error
        else:
            raise AssertionError(f"Expected collection to stop: {reason}")
    try:
        await collect(root / "unrouted", invalid, route_failures_to_sidecar=False)
    except ValueError as error:
        assert type(error).__name__ == "InvalidRolloutResult", error
    else:
        raise AssertionError("Unrouted protocol violations must stop collection")


if __name__ == "__main__":
    with TemporaryDirectory() as tmp:
        asyncio.run(main(Path(os.environ.get("GYM_RESULTS", tmp))))
